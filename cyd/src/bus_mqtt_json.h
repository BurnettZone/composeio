/*
 * bus_mqtt_json.h -- the JSON message and the topic of an MQTT state publish, and whether they fit their buffers.
 *
 * snprintf cuts what does not fit and still returns the length it wanted.  Used as it was, that sent a JSON object
 * without its end (a long value) or a topic with a cut name (a long name): a wrong message, silently.  Each builder
 * here returns what snprintf returns, and bus_fits() says whether that is a whole message in `cap` bytes; a message
 * that does not fit is not sent, and the sender counts it and says so (bus_mqtt.cpp, with BusTextRefusals).
 *
 * The texts are escaped as JSON asks and a text that is not UTF-8 is not sent (bus_json_text.h).  Pure C++ (no
 * ESP-IDF), run by native_mqtt_json.
 */
#ifndef BUS_MQTT_JSON_H
#define BUS_MQTT_JSON_H

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>

#include "bus_json_text.h"
#include "bus_text_refusal.h"

/* Does the string literal that begins at *p (the byte after its opening quote) spell `key` once its escapes are taken?
 * Moves *p past the closing quote, or to the end of the text when the literal does not close.  A key is ASCII, so an
 * escape is taken only as far as it can equal an ASCII byte: \" \\ \/ \b \f \n \r \t and \u00XX under 0x80; any other
 * escape, a \u that is not four hex digits, and any byte over 0x7f make a word that is not `key` (Python reads the key
 * the same way, and never finds a key with a NUL in it). */
inline bool bus_key_literal_is(const char** p, const char* key) {
    const char* s = *p;
    size_t i = 0;
    bool same = true;
    while (*s && *s != '"') {
        int c = (unsigned char)*s;
        if (c == '\\') {
            const char e = s[1];
            s += 2;
            if (e == 0) { s--; same = false; break; }
            switch (e) {
                case '"': c = '"'; break;
                case '\\': c = '\\'; break;
                case '/': c = '/'; break;
                case 'b': c = '\b'; break;
                case 'f': c = '\f'; break;
                case 'n': c = '\n'; break;
                case 'r': c = '\r'; break;
                case 't': c = '\t'; break;
                case 'u': {
                    int v = 0, k = 0;
                    for (; k < 4 && s[k]; k++) {
                        const char h = s[k];
                        const int d = h >= '0' && h <= '9' ? h - '0' : h >= 'a' && h <= 'f' ? h - 'a' + 10 : h >= 'A' && h <= 'F' ? h - 'A' + 10 : -1;
                        if (d < 0) break;
                        v = v * 16 + d;
                    }
                    if (k == 4) { s += 4; c = v < 0x80 ? v : -1; }
                    else { c = -1; }
                    break;
                }
                default: c = -1; break;
            }
        } else {
            s++;
        }
        if (c < 0 || key[i] == '\0' || key[i] != (char)c) same = false;   /* a \u0000 never equals a key byte: the key has none */
        else i++;
    }
    if (*s == '"') s++;
    *p = s;
    return same && key[i] == '\0';
}

/* Find the key `key` of the message and return a pointer to its value (the first byte after the colon and its blanks),
 * or nullptr.  TOP LEVEL ONLY: a key counts only when it stands between the braces of the message itself, whatever is
 * inside a value, a nested object, an array or a string; so a "src", "type", "ns", "scope" or "val" inside the value or
 * the data of a message is not the message's own.  When the key is there more than once the LAST one wins, which is
 * what Python's json.loads gives (a dict keeps the last).  The text is read once from left to right, with a depth
 * counter and no allocation and no call of itself, so the cost is the length of the text and a few locals on the
 * MQTT task's small stack, however deep the text nests.  Brackets are counted outside string literals only (escape-
 * aware).  A key is compared as the text it spells (see bus_key_literal_is).  A message that is not an object (blanks
 * allowed in front of its brace) has no key.  The text is read as far as it goes: one that is cut, or that is not
 * well-formed, gives the last match met before the break, as the reader always did (the board does not validate what
 * it reads; Python's json.loads would refuse such a text). */
inline const char* bus_json_value(const char* s, const char* key) {
    const char* p = s;
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
    if (*p != '{') return nullptr;
    p++;
    const char* found = nullptr;
    int depth = 1;
    bool key_next = true;                 /* at depth 1: the next string literal is a key */
    while (*p) {
        const char c = *p;
        if (c == '"') {
            p++;
            if (depth == 1 && key_next) {
                key_next = false;
                const bool hit = bus_key_literal_is(&p, key);
                if (hit) {
                    const char* q = p;
                    while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') q++;
                    if (*q == ':') {
                        q++;
                        while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') q++;
                        found = q;
                    }
                }
            } else {
                while (*p && *p != '"') {
                    if (*p == '\\' && p[1]) p++;
                    p++;
                }
                if (*p) p++;
            }
            continue;
        }
        if (c == '{' || c == '[') depth++;
        else if (c == '}' || c == ']') { if (--depth == 0) break; }
        else if (c == ',' && depth == 1) key_next = true;
        p++;
    }
    return found;
}

/* true when snprintf's result n is a whole string in a buffer of cap bytes (terminator included) */
inline bool bus_fits(int n, size_t cap) { return n >= 0 && (size_t)n < cap; }

/* The one writer of the message a board publishes: {"ns":..,"type":..,"src":..,"scope":"global","seq":N,<val>,<evt>,
 * <data>,<exp>}: the keys of the envelope first, then what the message carries, which is Python's order (BusMessage.to_json
 * writes ns, type, src, scope, seq and then val, evt, data).  The state text builder, the state number builder and the
 * publish builder (bus_mqtt_build.h) fill a BusEnvelope and call this, so there is one form of the message and one place
 * that writes it.  The order matters to a reader that takes the first key it meets (the boards before this change, which
 * read the first "src" anywhere in the text): a value or data that holds a "src" is behind the real one.  The reader of
 * this change takes the top-level key whatever the order (bus_json_value).  The text fields are escaped as JSON asks
 * (bus_json_text.h); a val of kind Json and a data are JSON text that the caller has already checked (bus_json_valid),
 * written as they are.  The result is the length the whole message needs, as snprintf gives it, so bus_fits() says
 * whether it is whole; a text that is not well-formed UTF-8 gives kBusJsonInvalidText and a number that is not finite
 * gives kBusJsonNotFinite. */
enum class BusEnvVal : uint8_t { None, Text, Number, Json };
struct BusEnvelope {
    const char* ns = "";
    const char* type = "state";       /* the wire name of the type */
    BusEnvVal val_kind = BusEnvVal::None;
    const char* val_text = "";        /* Text: escaped; Json: written as it is */
    double val_number = 0;
    const char* evt = nullptr;        /* written when not null */
    const char* data_json = nullptr;  /* written when not null */
    const char* src = "";
    unsigned long seq = 0;
    bool has_exp = false;
    unsigned long exp_s = 0;
};
inline int bus_mqtt_envelope(char* out, size_t cap, const BusEnvelope& e) {
    BusJsonText m(out, cap);
    m.lit("{\"ns\":\""); m.esc(e.ns);
    m.lit("\",\"type\":\""); m.lit(e.type);
    m.lit("\",\"src\":\""); m.esc(e.src);
    m.lit("\",\"scope\":\"global\",\"seq\":"); m.unsigned_number(e.seq);
    if (e.val_kind == BusEnvVal::Text) { m.lit(",\"val\":\""); m.esc(e.val_text); m.lit("\""); }
    else if (e.val_kind == BusEnvVal::Number) { m.lit(",\"val\":"); m.number(e.val_number); }
    else if (e.val_kind == BusEnvVal::Json) { m.lit(",\"val\":"); m.raw(e.val_text); }
    if (e.evt) { m.lit(",\"evt\":\""); m.esc(e.evt); m.lit("\""); }
    if (e.data_json) { m.lit(",\"data\":"); m.raw(e.data_json); }
    if (e.has_exp) { m.lit(",\"exp\":"); m.unsigned_number(e.exp_s); }
    m.lit("}");
    return m.finish();
}

/* {"ns":..,"type":"state","val":"<value>","src":..,"scope":"global","seq":N}: the three texts are escaped as JSON
 * asks (bus_json_text.h).  The result is the length the whole message needs, as snprintf gives it, so bus_fits() says
 * whether it is whole; a text that is not well-formed UTF-8 gives kBusJsonInvalidText. */
inline int bus_mqtt_state_text(char* out, size_t cap, const char* ns, const char* value, const char* src,
                               unsigned long seq) {
    BusEnvelope e;
    e.ns = ns; e.val_kind = BusEnvVal::Text; e.val_text = value; e.src = src; e.seq = seq;
    return bus_mqtt_envelope(out, cap, e);
}

/* the same with an unquoted number, %.10g: the smallest width that keeps every integer the fleet publishes exact.  A
 * number that is not finite is not JSON: kBusJsonNotFinite. */
inline int bus_mqtt_state_number(char* out, size_t cap, const char* ns, double value, const char* src,
                                 unsigned long seq) {
    BusEnvelope e;
    e.ns = ns; e.val_kind = BusEnvVal::Number; e.val_number = value; e.src = src; e.seq = seq;
    return bus_mqtt_envelope(out, cap, e);
}

/* <prefix>/global/<ns>.  A name that is not well-formed UTF-8 gives kBusJsonInvalidText, and one with an MQTT
 * wildcard (+ or #), which a publish topic may not hold, gives kBusTopicWildcard.  A control character or a quote in
 * a name is allowed in a topic, and is escaped in the message. */
inline int bus_mqtt_topic(char* out, size_t cap, const char* prefix, const char* ns) {
    if (!bus_utf8_valid(ns, strlen(ns))) { if (cap) out[0] = '\0'; return kBusJsonInvalidText; }
    if (strpbrk(ns, "+#")) { if (cap) out[0] = '\0'; return kBusTopicWildcard; }
    return snprintf(out, cap, "%s/global/%s", prefix, ns);
}

/* Both the message and its topic must be whole.  True when they are.  When one is not (the message is looked at first),
 * the publish is refused: it is counted in `refused`, *say tells whether the line is to be written now (the first, then
 * one in 10 s), and *needed and *room are the size that part wanted and the room it has, for that line.  A part that
 * could not be built at all (a text that is not UTF-8, a number that is not finite, a name with a wildcard) leaves its
 * negative code in *needed (kBusJsonInvalidText and the others in bus_json_text.h). */
inline bool bus_mqtt_send_ok(BusTextRefusals& refused, int64_t now_us, int n_payload, size_t payload_cap, int n_topic,
                             size_t topic_cap, int* needed, size_t* room, bool* say) {
    if (say) *say = false;
    if (bus_fits(n_payload, payload_cap) && bus_fits(n_topic, topic_cap)) return true;
    const bool payload_part = !bus_fits(n_payload, payload_cap);
    if (needed) *needed = payload_part ? n_payload : n_topic;
    if (room) *room = (payload_part ? payload_cap : topic_cap) - 1;
    const bool s = refused.note(now_us);
    if (say) *say = s;
    return false;
}

#endif /* BUS_MQTT_JSON_H */
