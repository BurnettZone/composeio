/*
 * bus_mqtt_json.h -- the JSON message and the topic of an MQTT state publish, and whether they fit their buffers.
 *
 * snprintf cuts what does not fit and still returns the length it wanted.  Used as it was, that sent a JSON object
 * without its end (a long value) or a topic with a cut name (a long name): a wrong message, silently.  Each builder
 * here returns what snprintf returns, and bus_fits() says whether that is a whole message in `cap` bytes; a message
 * that does not fit is not sent, and the sender counts it and says so (bus_mqtt.cpp, with BusTextRefusals).
 *
 * The text of a value is put in as it is: it is not escaped (a quote or a control character in a value is sent as it
 * is, which is not valid JSON; no value the firmware publishes holds one).  Pure C++ (no ESP-IDF), run by native_mqtt_json.
 */
#ifndef BUS_MQTT_JSON_H
#define BUS_MQTT_JSON_H

#include <cstddef>
#include <cstdint>
#include <cstdio>

#include "bus_text_refusal.h"

/* true when snprintf's result n is a whole string in a buffer of cap bytes (terminator included) */
inline bool bus_fits(int n, size_t cap) { return n >= 0 && (size_t)n < cap; }

/* {"ns":..,"type":"state","val":"<value>","src":..,"scope":"global","seq":N} */
inline int bus_mqtt_state_text(char* out, size_t cap, const char* ns, const char* value, const char* src,
                               unsigned long seq) {
    return snprintf(out, cap,
                    "{\"ns\":\"%s\",\"type\":\"state\",\"val\":\"%s\","
                    "\"src\":\"%s\",\"scope\":\"global\",\"seq\":%lu}",
                    ns, value, src, seq);
}

/* the same with an unquoted number, %.10g: the smallest width that keeps every integer the fleet publishes exact */
inline int bus_mqtt_state_number(char* out, size_t cap, const char* ns, double value, const char* src,
                                 unsigned long seq) {
    return snprintf(out, cap,
                    "{\"ns\":\"%s\",\"type\":\"state\",\"val\":%.10g,"
                    "\"src\":\"%s\",\"scope\":\"global\",\"seq\":%lu}",
                    ns, value, src, seq);
}

/* <prefix>/global/<ns> */
inline int bus_mqtt_topic(char* out, size_t cap, const char* prefix, const char* ns) {
    return snprintf(out, cap, "%s/global/%s", prefix, ns);
}

/* Both the message and its topic must fit.  True when they do.  When one does not (the message is looked at first),
 * the publish is refused: it is counted in `refused`, *say tells whether the line is to be written now (the first, then
 * one in 10 s), and *needed and *room are the size that part wanted and the room it has, for that line. */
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
