/*
 * state_json.h -- the size rule for the bus "state" message the controllers
 * publish into a fixed char buffer.  PURE C++ (no Arduino, no ArduinoJson),
 * host-tested by hosttest/client_id_tests.cpp.
 *
 * The message is  {"ns":"..","type":"state","val":"..","src":"<client id>",
 * "ts":<seconds>,"scope":"global","seq":<n>}  as ArduinoJson writes it.
 * serializeJson() into a buffer that is too small writes a cut text with NO
 * end of string, and a publish that takes its length with strlen() then sends
 * the bytes that follow on the stack.  So a caller measures first, and sends
 * only a text that fits (state_json_fits); it never passes a length larger
 * than what was written.
 *
 * Longest answer the callers can make, with the longest client id:
 *   fixed text                      STATE_JSON_FIXED  (the skeleton below)
 *   ns   _device/<id>/status        8 + 23 + 7 = 38   (device id buffer is 24)
 *   val  an answer in a 96-byte buffer                95
 *   src  the client id                                31  (CLIENT_ID_MAX_LEN)
 *   ts   millis()/1000.0, at most "4294967.295"         11
 *   seq  a 32-bit counter, at most "4294967295"         10
 *   sum 72 + 38 + 95 + 31 + 11 + 10 = 257, and 258 with the end of string.
 * STATE_PAYLOAD_CAP (264) is the size of every payload buffer that carries the
 * id; the static_assert below fails the build if it is ever smaller than the sum.
 * A value with quotes, backslashes or control characters is written longer
 * (escapes); that is what the measure-first rule is for.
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
