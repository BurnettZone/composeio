/*
 * bus_text_refusal.h -- a text that is longer than the room of its transport is refused, counted, and said once.
 *
 * Both receive paths that can meet such a text (MQTT: handle_data in bus_mqtt.cpp; UART: deliver in bus_uart.cpp) drop
 * the whole event: the board keeps the last value it had, and nothing is cut to fit.  Without a count and a line the
 * drop is invisible, so each path keeps a BusTextRefusals and writes its log line only when note() says so: the first
 * refusal, then at most one line every 10 seconds, each line carrying the running total.  A sender that repeats a long
 * text at a steady rate therefore cannot fill the log (the log write is the slow part of an rx task).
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
