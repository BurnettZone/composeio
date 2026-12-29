/*
 * bus_mqtt_build.h -- the message and the topic of a BusPublish (bus_publish.h), and the check of the JSON text it carries.
 *
 * A caller of BusTransport::publish hands over JSON text for a state's `val` and an event's `data`.  That text goes into
 * the message as it is, so it is checked first: bus_json_valid says whether a text is one whole JSON value.  A message
 * that breaks a rule, or does not fit its buffer, is refused whole (native_bus_build: rules, edge_of_the_buffer).  The
 * builder returns what snprintf returns, a negative code for a refusal (the codes below and kBusJsonInvalidText), and the
 * message is written by the writer of bus_mqtt_json.h, the one the string and number states use (native_bus_build:
 * one_writer_of_the_envelope).
 *
 * What bus_json_valid takes is JSON as RFC 8259 writes it, with these limits of this board, each held by a case of
 * native_bus_build:
 *   - containers nest at most kBusJsonDepthMax (8) deep;
 *   - a \u escape of a lone surrogate half is refused (Python's json takes it);
 *   - the text must be well-formed UTF-8 (bus_utf8_valid);
 *   - a number is read by its grammar only: one outside the range of a double (1e999) is taken, and Python reads it as infinity;
 *     an integer of more than 4,300 digits is taken, and Python's json refuses it (a limit of its int conversion).
 * It uses no allocation and holds a stack of kBusJsonDepthMax bytes.
 *
 * Pure C++ (no ESP-IDF), run by native_bus_build.
 */
#ifndef BUS_MQTT_BUILD_H
#define BUS_MQTT_BUILD_H

#include <cstddef>
#include <cstdint>
#include <cstring>

#include "bus_json_text.h"
#include "bus_mqtt_json.h"
#include "bus_name.h"
#include "bus_publish.h"
#include "bus_wire_codes.h"

/* Settings: how many bytes of message and of will this build has room for.  Zero, the default, builds no buffer and
 * the MQTT transport keeps the answers of a transport without publish (bus_mqtt.cpp). */
#ifndef CXC_BUS_PUBLISH_CAP
#define CXC_BUS_PUBLISH_CAP 0
#endif
#ifndef CXC_BUS_WILL_CAP
#define CXC_BUS_WILL_CAP 0
#endif
static constexpr size_t kBusPublishCap = CXC_BUS_PUBLISH_CAP;
static constexpr size_t kBusWillCap = CXC_BUS_WILL_CAP;
static constexpr size_t kBusTopicCap = 128;
static constexpr size_t kBusEvtMax = 23;          /* bytes of an event tag */
static constexpr int kBusJsonDepthMax = 8;        /* containers inside containers */

/* What the builder returns instead of a length for a message that breaks a rule of publish. */
static constexpr int kBusPublishBadValue = -5;       /* val_json is not one whole JSON value */
static constexpr int kBusPublishBadData = -6;        /* data_json is not one whole JSON object */
static constexpr int kBusPublishBadType = -7;        /* a type other than State or Event */
static constexpr int kBusPublishBadName = -8;        /* the name is null, empty or over 95 bytes */
static constexpr int kBusPublishBadEvt = -9;         /* an event's tag is null, empty or over kBusEvtMax bytes */
static constexpr int kBusPublishRetainEvent = -10;   /* retain set on an event */
static constexpr int kBusPublishMisplaced = -11;     /* evt or data on a state, or val on an event */
static constexpr int kBusPublishExpiryUnretained = -12;  /* an age limit on a message that is not retained */
static constexpr int kBusPublishFromClientTask = -13;    /* called on the task of the MQTT client (bus_publish_core.h) */
static constexpr int kBusPublishWillShape = -14;     /* a will that is not a retained state */
static constexpr int kBusPublishWillStarted = -15;   /* a will set after start() */
static constexpr int kBusPublishNoRoom = -16;        /* this build has no room for a message or a will (the cap is 0) */
static constexpr int kBusPublishWillTooBig = -17;    /* the will does not fit the client's connect message (the client's buffer) */

inline const char* bus_publish_why(int code) {
    switch (code) {
        case kBusJsonInvalidText: return "a text or a name is not well-formed UTF-8";
        case kBusJsonNotFinite: return "a number is not finite";
        case kBusTopicWildcard: return "the name has + or #";
        case kBusPublishBadValue: return "val is not one whole JSON value";
        case kBusPublishBadData: return "data is not one whole JSON object";
        case kBusPublishBadType: return "this message type cannot be published (a state or an event can)";
        case kBusPublishBadName: return "the name is empty or over 95 bytes";
        case kBusPublishBadEvt: return "the event tag is empty or over 23 bytes";
        case kBusPublishRetainEvent: return "an event cannot be retained";
        case kBusPublishMisplaced: return "a field of the other type is set";
        case kBusPublishExpiryUnretained: return "an age limit needs a retained state";
        case kBusPublishFromClientTask: return "called on the task of the MQTT client";
        case kBusPublishWillShape: return "a will is a retained state";
        case kBusPublishWillStarted: return "the will was set after start";
        case kBusPublishNoRoom: return "this build has no room for it";
        case kBusPublishWillTooBig: return "the will does not fit the client's connect message";
        default: return "refused";
    }
}

/* ---- the client's buffer, and the CONNECT message that must fit in it ----
 *
 * A last will is part of the CONNECT message the client sends when it connects, and the client builds that message in its
 * one buffer, whole, never in parts.  If the message does not fit, the client cannot make it and every connect fails
 * ("Connect message cannot be created", esp-mqtt, esp_mqtt_connect in mqtt_client.c), so the board never comes up on the broker.  What the
 * message holds and what it takes in the buffer, from the esp-mqtt this tree builds with (ESP-IDF 5.5.2, the files under
 * components/mqtt/esp-mqtt/):
 *   - the fixed header's room, 5 bytes: MQTT_MAX_FIXED_HEADER_SIZE in lib/mqtt_msg.c, taken at the start of mqtt_msg_connect
 *     (set_message_header_size);
 *   - the variable header of MQTT 3.1.1, 10 bytes: MQTT_3_1_1_VARIABLE_HEADER_SIZE, checked in mqtt_msg_connect (this client
 *     sets no protocol_ver, so it speaks 3.1.1);
 *   - each text that follows is its bytes and 2 for its length: append_string (the check is
 *     `length + len + 2 > buffer_length`, so a message that fills the buffer exactly is made): in mqtt_msg_connect, the client
 *     id, then the will topic and the will message (its length is the `msg_len` the board gives), then a user name (when it
 *     is not empty) and a password (when it is not empty; with no user name an empty one, 2 bytes, goes first);
 *   - the buffer is `buffer.out_size` when that is above 0, else `buffer.size`: esp_mqtt_set_config in mqtt_client.c, and this board sets only
 *     `buffer.size`, from kBusMqttBuffer below, so it is the same number the board's configuration uses.
 * bus_mqtt_connect_size is that sum; a test in python/tests/test_bus_publish_in_chip_code.py reads the
 * numbers out of the esp-mqtt source when it is installed, and cyd/src/bus_mqtt_build_selftest.cpp holds the sum at its
 * boundary (a will that fits to the byte, and one byte more). */
#ifdef QUALIA_DISPLAY
static constexpr size_t kBusMqttBuffer = 4096;          /* structured states (contact arrays) */
#elif defined(CXC_BUS_MQTT_BUFFER)
static constexpr size_t kBusMqttBuffer = CXC_BUS_MQTT_BUFFER;   /* a build setting: a larger structured state */
#else
static constexpr size_t kBusMqttBuffer = 1024;
#endif
static constexpr size_t kMqttConnectFixed = 5;
static constexpr size_t kMqttConnectVariable = 10;
static constexpr size_t kMqttStringHead = 2;

/* The bytes the CONNECT message takes in the client's buffer for a client id, a will (topic and message lengths) and a login
 * (user name and password lengths; 0 for none). */
inline size_t bus_mqtt_connect_size(size_t id_len, size_t will_topic_len, size_t will_msg_len, size_t user_len, size_t pass_len) {
    size_t n = kMqttConnectFixed + kMqttConnectVariable + kMqttStringHead + id_len;
    n += kMqttStringHead + will_topic_len + kMqttStringHead + will_msg_len;
    if (user_len) n += kMqttStringHead + user_len;
    if (pass_len) n += (user_len ? 0 : kMqttStringHead) + kMqttStringHead + pass_len;
    return n;
}

/* The login esp-mqtt takes out of a broker URI (esp_mqtt_client_set_uri in mqtt_client.c): the text between "//" and the first '@' of the
 * authority, split at its first ':' into a user name and a password.  *user and *pass are their lengths (0 when there is none). */
inline void bus_mqtt_uri_login(const char* uri, size_t* user, size_t* pass) {
    *user = 0; *pass = 0;
    const char* p = uri ? strstr(uri, "//") : nullptr;
    if (!p) return;
    p += 2;
    const char* end = p + strcspn(p, "/?#");
    const char* at = (const char*)memchr(p, '@', (size_t)(end - p));
    if (!at) return;
    const char* colon = (const char*)memchr(p, ':', (size_t)(at - p));
    *user = (size_t)((colon ? colon : at) - p);
    if (colon) *pass = (size_t)(at - colon - 1);
}

/* ---- is this text one whole JSON value ---- */

namespace bus_json_check {

inline bool is_space(char c) { return c == ' ' || c == '\t' || c == '\n' || c == '\r'; }
inline bool is_digit(char c) { return c >= '0' && c <= '9'; }

inline void skip_space(const char* s, size_t n, size_t& i) { while (i < n && is_space(s[i])) i++; }

/* a string literal at s[i] (the opening quote): the escapes JSON has, no raw control character, no lone surrogate half */
inline bool string_lit(const char* s, size_t n, size_t& i) {
    if (i >= n || s[i] != '"') return false;
    i++;
    while (i < n) {
        const unsigned char c = (unsigned char)s[i];
        if (c == '"') { i++; return true; }
        if (c < 0x20) return false;
        if (c != '\\') { i++; continue; }
        if (i + 1 >= n) return false;
        const char e = s[i + 1];
        if (e == '"' || e == '\\' || e == '/' || e == 'b' || e == 'f' || e == 'n' || e == 'r' || e == 't') { i += 2; continue; }
        if (e != 'u') return false;
        if (i + 6 > n) return false;
        const int32_t cp = bus_hex4(s + i + 2);
        if (cp < 0) return false;
        i += 6;
        if (cp >= 0xDC00 && cp <= 0xDFFF) return false;                  /* a low half with no high half before it */
        if (cp >= 0xD800 && cp <= 0xDBFF) {
            if (i + 6 > n || s[i] != '\\' || s[i + 1] != 'u') return false;
            const int32_t lo = bus_hex4(s + i + 2);
            if (lo < 0xDC00 || lo > 0xDFFF) return false;
            i += 6;
        }
    }
    return false;                                                        /* no closing quote */
}

/* a number at s[i]: -?(0|[1-9][0-9]*)(.[0-9]+)?([eE][+-]?[0-9]+)? */
inline bool number_lit(const char* s, size_t n, size_t& i) {
    if (i < n && s[i] == '-') i++;
    if (i >= n || !is_digit(s[i])) return false;
    if (s[i] == '0') i++;
    else while (i < n && is_digit(s[i])) i++;
    if (i < n && s[i] == '.') {
        i++;
        if (i >= n || !is_digit(s[i])) return false;
        while (i < n && is_digit(s[i])) i++;
    }
    if (i < n && (s[i] == 'e' || s[i] == 'E')) {
        i++;
        if (i < n && (s[i] == '+' || s[i] == '-')) i++;
        if (i >= n || !is_digit(s[i])) return false;
        while (i < n && is_digit(s[i])) i++;
    }
    return true;
}

inline bool word_lit(const char* s, size_t n, size_t& i, const char* w) {
    const size_t k = strlen(w);
    if (i + k > n || strncmp(s + i, w, k) != 0) return false;
    i += k;
    return true;
}

}  // namespace bus_json_check

/* true when s[0..n) is exactly one JSON value (blanks around it allowed) */
inline bool bus_json_valid(const char* s, size_t n) {
    using namespace bus_json_check;
    if (!s || n == 0 || !bus_utf8_valid(s, n)) return false;
    char stack[kBusJsonDepthMax];          /* 'o' or 'a' for each open container */
    int depth = 0;
    size_t i = 0;
    enum class St : uint8_t { Value, ValueOrEnd, KeyOrEnd, Key, Colon, After } st = St::Value;
    skip_space(s, n, i);
    for (;;) {
        if (st == St::Value || st == St::ValueOrEnd) {
            if (i >= n) return false;
            const char c = s[i];
            if (st == St::ValueOrEnd && c == ']') {
                depth--; i++; st = St::After;
            } else if (c == '{' || c == '[') {
                if (depth >= kBusJsonDepthMax) return false;
                stack[depth++] = c == '{' ? 'o' : 'a';
                i++;
                st = c == '{' ? St::KeyOrEnd : St::ValueOrEnd;
            } else {
                if (c == '"') { if (!string_lit(s, n, i)) return false; }
                else if (c == 't') { if (!word_lit(s, n, i, "true")) return false; }
                else if (c == 'f') { if (!word_lit(s, n, i, "false")) return false; }
                else if (c == 'n') { if (!word_lit(s, n, i, "null")) return false; }
                else if (!number_lit(s, n, i)) return false;
                st = St::After;
            }
        } else if (st == St::KeyOrEnd || st == St::Key) {
            if (i >= n) return false;
            if (st == St::KeyOrEnd && s[i] == '}') { depth--; i++; st = St::After; }
            else { if (!string_lit(s, n, i)) return false; st = St::Colon; }
        } else if (st == St::Colon) {
            if (i >= n || s[i] != ':') return false;
            i++; st = St::Value;
        } else {                                                          /* After a value */
            if (depth == 0) { skip_space(s, n, i); return i == n; }
            if (i >= n) return false;
            const char c = s[i];
            const char open = stack[depth - 1];
            if (c == ',') { i++; st = open == 'o' ? St::Key : St::Value; }
            else if ((c == '}' && open == 'o') || (c == ']' && open == 'a')) { depth--; i++; }
            else return false;
        }
        skip_space(s, n, i);
    }
}

/* one whole JSON object: valid, and its first character is a brace */
inline bool bus_json_object_valid(const char* s, size_t n) {
    if (!s || !bus_json_valid(s, n)) return false;
    size_t i = 0;
    while (i < n && bus_json_check::is_space(s[i])) i++;
    return i < n && s[i] == '{';
}

/* ---- the rules of a publish, and its message ---- */

/* The rules a BusPublish must meet before a message is built: 0 when it meets them, else the code of the first rule it
 * breaks, in the order of the code below.  Retain and age limit follow Python's table (RETAIN_BY_TYPE): a state may be
 * retained and an event is not, so an event with retain set is refused; an age limit on a message that is not a retained
 * state is refused (native_bus_build: rules). */
inline int bus_publish_check(const BusPublish& m) {
    if (m.type != BusMessageType::State && m.type != BusMessageType::Event) return kBusPublishBadType;
    if (!bus_name_whole(m.ns) || !m.ns[0]) return kBusPublishBadName;
    const bool event = m.type == BusMessageType::Event;
    if (event ? (m.val_json != nullptr) : (m.evt != nullptr || m.data_json != nullptr)) return kBusPublishMisplaced;
    if (event && m.retain) return kBusPublishRetainEvent;
    if (m.expiry_s != 0 && !m.retain) return kBusPublishExpiryUnretained;
    if (event) {
        const size_t k = m.evt ? strlen(m.evt) : 0;
        if (k == 0 || k > kBusEvtMax) return kBusPublishBadEvt;
        if (m.data_json && !bus_json_object_valid(m.data_json, strlen(m.data_json))) return kBusPublishBadData;
    } else if (m.val_json && !bus_json_valid(m.val_json, strlen(m.val_json))) {
        return kBusPublishBadValue;
    }
    return 0;
}

/* The whole message of `m` from a board whose id is `src`, with sequence number `seq`, into `out` of `cap` bytes.  The
 * result is a length as snprintf gives it (bus_fits says whether it is whole) or a negative code of a refusal. */
inline int bus_mqtt_publish_text(char* out, size_t cap, const BusPublish& m, const char* src, unsigned long seq) {
    const int bad = bus_publish_check(m);
    if (bad) { if (cap) out[0] = '\0'; return bad; }
    BusEnvelope e;
    e.ns = m.ns;
    e.type = bus_message_type_name(m.type);
    if (m.val_json) { e.val_kind = BusEnvVal::Json; e.val_text = m.val_json; }
    e.evt = m.evt;
    e.data_json = m.data_json;
    e.src = src;
    e.seq = seq;
    if (m.expiry_s != 0) { e.has_exp = true; e.exp_s = m.expiry_s; }
    return bus_mqtt_envelope(out, cap, e);
}

/* QoS of a publish: a state 1, an event 0 (as Python's table for these two types) */
inline int bus_publish_qos(const BusPublish& m) { return m.type == BusMessageType::State ? 1 : 0; }

#endif /* BUS_MQTT_BUILD_H */
