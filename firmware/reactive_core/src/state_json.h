/*
 * state_json.h -- the size rule for the bus "state" message the controllers
 * publish into a fixed char buffer, and the one function that applies it.
 * No Arduino include; state_json_write() is a template on the ArduinoJson
 * document, so a host test runs it with the real ArduinoJson
 * (hosttest/state_json_tests.cpp, in env:native_test).
 *
 * The message is  {"ns":"..","type":"state","val":"..","src":"<client id>",
 * "ts":<seconds>,"scope":"global","seq":<n>}  as ArduinoJson writes it.
 * serializeJson() into a buffer that is too small writes a cut text with NO
 * end of string, and a publish that takes its length with strlen() then sends
 * the bytes that follow on the stack.  So the publishers call state_json_write():
 * it measures, writes only a text that fits, and returns the bytes written, or 0
 * for "do not send".  A caller publishes only when the result is above 0, and
 * with exactly that length.
 *
 * Longest answer controller_main.cpp can make, with the longest client id, with
 * no character that needs an escape:
 *   fixed text                      STATE_JSON_FIXED  (the skeleton below)
 *   ns   _device/<id>/status        8 + 23 + 7 = 38   (device id buffer is 24)
 *   val  an answer in a 96-byte buffer                95
 *   src  the client id                                31  (CLIENT_ID_MAX_LEN)
 *   ts   millis()/1000.0, at most "4294967.295"         11
 *   seq  a 32-bit counter, at most "4294967295"         10
 *   sum 72 + 38 + 95 + 31 + 11 + 10 = 257, and 258 with the end of string.
 * STATE_PAYLOAD_CAP (264) is the size of every payload buffer that carries the
 * id; the static_assert below fails the build if it is ever smaller than that sum.
 * Not in the sum: a quote, a backslash or a control character is written as two
 * or six bytes, and main.cpp's demo/echo repeats any text it receives.  Those
 * texts can be longer than the sum; state_json_write() then sends the short
 * answer (or nothing), never a cut text.
 */
#pragma once

#include <cstddef>
#include "client_id.h"

/* The message with every variable part empty. */
static const char STATE_JSON_SKELETON[] =
    "{\"ns\":\"\",\"type\":\"state\",\"val\":\"\",\"src\":\"\",\"ts\":,\"scope\":\"global\",\"seq\":}";
static const size_t STATE_JSON_FIXED = sizeof(STATE_JSON_SKELETON) - 1;

static const size_t STATE_NS_MAX  = 38;   /* "_device/" + 23-char device id + "/status" */
static const size_t STATE_VAL_MAX = 95;   /* an answer is built in a 96-byte buffer */
static const size_t STATE_TS_MAX  = 11;   /* "4294967.295" */
static const size_t STATE_SEQ_MAX = 10;   /* "4294967295" */

/* Bytes of the message for these lengths (no escapes), not counting an end of string. */
constexpr size_t state_json_len(size_t ns, size_t val, size_t id, size_t ts, size_t seq) {
    return STATE_JSON_FIXED + ns + val + id + ts + seq;
}

static const size_t STATE_JSON_WORST =
    STATE_JSON_FIXED + STATE_NS_MAX + STATE_VAL_MAX + CLIENT_ID_MAX_LEN + STATE_TS_MAX + STATE_SEQ_MAX;

/* The size of a payload buffer that carries the client id. */
static const size_t STATE_PAYLOAD_CAP = 264;

static_assert(STATE_PAYLOAD_CAP >= STATE_JSON_WORST + 1,
              "state payload buffer: the longest answer with the longest id and its end must fit");

/* True when a text of `measured` bytes (measureJson) fits a buffer of `cap`
 * bytes with its end of string. */
inline bool state_json_fits(size_t measured, size_t cap) {
    return cap > 0 && measured < cap;
}

/* The whole guard, on a document and a buffer (ArduinoJson 6: measureJson and
 * serializeJson are found through the document's own namespace).
 *   1. measure; if the text fits `cap` (with its end of string), write it;
 *   2. else, when `short_val` is not null, put it in the "val" field, measure
 *      again, and write that if it fits;
 *   3. else write nothing.
 * Returns the bytes written (above 0, the end of string is at buf[result]) or 0
 * for "do not send".  A caller publishes only when the result is above 0, and
 * with exactly that length.  `*used_short`, if given, says the short text went in. */
template <typename Doc>
size_t state_json_write(Doc& doc, char* buf, size_t cap, const char* short_val,
                        bool* used_short = nullptr) {
    if (used_short) *used_short = false;
    if (buf == nullptr) return 0;
    size_t need = measureJson(doc);
    if (!state_json_fits(need, cap)) {
        if (short_val == nullptr) return 0;
        doc["val"] = short_val;
        need = measureJson(doc);
        if (!state_json_fits(need, cap)) return 0;
        if (used_short) *used_short = true;
    }
    const size_t written = serializeJson(doc, buf, cap);
    return written == need ? written : 0;
}
