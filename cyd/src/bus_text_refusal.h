/*
 * bus_text_refusal.h -- a text that is longer than the room of its transport is refused, counted, and said once.
 *
 * Both receive paths that can meet such a text (MQTT: handle_data in bus_mqtt.cpp; UART: deliver in bus_uart.cpp) drop
 * the whole event: the board keeps the last value it had, and nothing is cut to fit.  Without a count and a line the
 * drop is invisible, so each path keeps a BusTextRefusals and writes its log line only when note() says so: the first
 * refusal, then at most one line every 10 seconds, each line carrying the running total.  A sender that repeats a long
 * text at a steady rate therefore cannot fill the log (the log write is the slow part of an rx task).
 *
 * A message too large for the MQTT receive buffer is dropped before its name can be read.  It goes through the same
 * counter (bus_mqtt_drop_oversize below); its log line can say only what is known at that point: the topic it came
 * on and its size.  A message that arrives in parts is counted once, at its first part.
 *
 * bus_json_string is the MQTT string reader, here (and not in bus_mqtt.cpp) so that its edge is tested on the host:
 * `cap` bytes with the terminator hold `cap - 1` text bytes; one more is refused, never cut.
 * Pure C++ (no ESP-IDF).
 */
#ifndef BUS_TEXT_REFUSAL_H
#define BUS_TEXT_REFUSAL_H

#include <cstddef>
#include <cstdint>

static constexpr int64_t kBusRefusalLogIntervalUs = 10 * 1000000LL;

struct BusTextRefusals {
    uint32_t total = 0;
    int64_t last_log_us = 0;
    bool logged = false;
    /* count one refused text; true when its log line is to be written now */
    bool note(int64_t now_us) {
        total++;
        if (logged && now_us - last_log_us < kBusRefusalLogIntervalUs) return false;
        logged = true;
        last_log_us = now_us;
        return true;
    }
};

/* What an MQTT data event is, by its sizes alone: `offset` is where its bytes start in the message, `data_len` how
 * many it carries, `total_len` the whole message, `payload_cap` the size of the buffer the message is read into (a
 * message of payload_cap bytes or more does not fit with its terminator). */
enum class BusMqttSize : uint8_t {
    Read,           /* the whole message, and it fits: read it */
    TooLarge,       /* the whole message, and it does not fit the payload buffer */
    FragmentFirst,  /* the first part of a message that arrives in parts: the only part that names its topic */
    FragmentRest,   /* a later part: the message was counted at its first part */
};

inline BusMqttSize bus_mqtt_size_route(int offset, int data_len, int total_len, int payload_cap) {
    if (offset != 0) return BusMqttSize::FragmentRest;
    if (data_len != total_len) return BusMqttSize::FragmentFirst;
    if (data_len >= payload_cap) return BusMqttSize::TooLarge;
    return BusMqttSize::Read;
}

/* True when the event is to be dropped (everything but Read).  A message is counted once: a too-large one when it
 * arrives, a fragmented one at its first part, never at a later part.  *say is set when a log line is to be written
 * now (the same rule as every other refusal: the first, then one in 10 s). */
inline bool bus_mqtt_drop_oversize(BusMqttSize r, BusTextRefusals& refused, int64_t now_us, bool* say) {
    if (say) *say = false;
    if (r == BusMqttSize::Read) return false;
    if (r == BusMqttSize::FragmentRest) return true;
    const bool s = refused.note(now_us);
    if (say) *say = s;
    return true;
}

/* A topic as a log line can carry it: printable bytes only (a topic is whatever a publisher sent), at most cap - 1
 * characters, ending in "..." when it was longer.  cap must be at least 5. */
inline void bus_topic_for_log(const char* topic, int topic_len, char* out, size_t cap) {
    if (!out || cap < 5) return;
    size_t len = (topic && topic_len > 0) ? (size_t)topic_len : 0;
    const bool cut = len > cap - 1;
    const size_t shown = cut ? cap - 4 : len;
    for (size_t i = 0; i < shown; i++) {
        const unsigned char c = (unsigned char)topic[i];
        out[i] = (c >= 0x20 && c < 0x7f) ? (char)c : '?';
    }
    size_t n = shown;
    if (cut) { out[n++] = '.'; out[n++] = '.'; out[n++] = '.'; }
    out[n] = '\0';
}

/* Copy the JSON string literal at *p* into buf (unescaping \" \\ \/; other escapes copied through).  Returns false if
 * it is not a string, does not end, or does not fit `cap - 1` bytes; *too_long (when given) says it was the last: the
 * literal was well formed up to the room and had more text, and buf then holds the head of it, which the caller must
 * not use. */
inline bool bus_json_string(const char* p, char* buf, size_t cap, bool* too_long = nullptr) {
    if (too_long) *too_long = false;
    if (!p || *p != '"' || cap == 0) return false;
    p++;
    size_t n = 0;
    while (*p && *p != '"' && n + 1 < cap) {
        char c = *p;
        if (c == '\\' && p[1]) {
            p++;
            c = *p;
            if (c == 'n') c = '\n';
            else if (c == 't') c = '\t';
        }
        buf[n++] = c;
        p++;
    }
    buf[n] = '\0';
    if (*p == '"') return true;
    if (too_long && *p) *too_long = true;
    return false;
}

#endif /* BUS_TEXT_REFUSAL_H */
