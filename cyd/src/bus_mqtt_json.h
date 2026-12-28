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

/* Find `"key"` followed by a colon and return a pointer to its value (first non-space char after the colon), or
 * nullptr.  Flat scan: the first match in the text wins, at any depth.  It does not track braces, so a key inside a
 * nested object is found as well: for {"ns":"x/y","val":{"type":"event","src":"cyd-01"}} it finds the nested type and
 * src.  String literals are skipped escape-aware, so a key written inside a string is not found.  A message that
 * carries its own src and type before its val is therefore read right. */
inline const char* bus_json_value(const char* s, const char* key) {
    size_t klen = strlen(key);
    const char* p = s;
    while ((p = strchr(p, '"')) != nullptr) {
        const char* k = p + 1;
        if (strncmp(k, key, klen) == 0 && k[klen] == '"') {
            const char* q = k + klen + 1;
            while (*q == ' ' || *q == '\t') q++;
            if (*q == ':') {
                q++;
                while (*q == ' ' || *q == '\t') q++;
                return q;
            }
        }
        /* skip this string literal (escape-aware) */
        p++;
        while (*p && *p != '"') {
            if (*p == '\\' && p[1]) p++;
            p++;
        }
        if (*p) p++;
    }
    return nullptr;
}

/* true when snprintf's result n is a whole string in a buffer of cap bytes (terminator included) */
inline bool bus_fits(int n, size_t cap) { return n >= 0 && (size_t)n < cap; }

/* The one writer of the message a board publishes: {"ns":..,"type":..,<val>,<evt>,<data>,"src":..,"scope":"global",
 * "seq":N,<exp>}.  The state text builder, the state number builder and the publish builder (bus_mqtt_build.h) fill a
 * BusEnvelope and call this, so there is one form of the message and one place that writes it.  The text fields are
 * escaped as JSON asks (bus_json_text.h); a val of kind Json and a data are JSON text that the caller has already
 * checked (bus_json_valid), written as they are.  The result is the length the whole message needs, as snprintf gives
 * it, so bus_fits() says whether it is whole; a text that is not well-formed UTF-8 gives kBusJsonInvalidText and a
 * number that is not finite gives kBusJsonNotFinite. */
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
    m.lit("\"");
    if (e.val_kind == BusEnvVal::Text) { m.lit(",\"val\":\""); m.esc(e.val_text); m.lit("\""); }
    else if (e.val_kind == BusEnvVal::Number) { m.lit(",\"val\":"); m.number(e.val_number); }
    else if (e.val_kind == BusEnvVal::Json) { m.lit(",\"val\":"); m.raw(e.val_text); }
    if (e.evt) { m.lit(",\"evt\":\""); m.esc(e.evt); m.lit("\""); }
    if (e.data_json) { m.lit(",\"data\":"); m.raw(e.data_json); }
    m.lit(",\"src\":\""); m.esc(e.src);
    m.lit("\",\"scope\":\"global\",\"seq\":"); m.unsigned_number(e.seq);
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
