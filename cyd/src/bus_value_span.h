/*
 * bus_value_span.h -- the text span of a structured JSON value (object or array) in a bus payload, as the
 * MQTT transport takes it, as pure C++ so that its edges are tested on the host (bus_mailbox_selftest).
 *
 * The span is the balanced bracket text, VERBATIM (the consuming widget parses it); brackets inside string literals
 * do not count.  Three answers:
 *   Ok          balanced, and it fits `cap` bytes with its terminator: *n is its length
 *   Oversize    balanced, but it does not fit `cap` bytes with its terminator: *n is its length
 *   Unbalanced  it never ends: not a state
 * The text size of the MQTT transport is a build setting (bus_transport.h), so the edge between "fits" and "too
 * large" moves with it.
 */
#ifndef BUS_VALUE_SPAN_H
#define BUS_VALUE_SPAN_H

#include <cstddef>

enum class BusSpan { Ok, Oversize, Unbalanced };

__attribute__((always_inline)) inline BusSpan bus_structured_span(const char* val, size_t cap, size_t* n) {
    const char* end = nullptr;
    int depth = 0;
    bool in_str = false;
    for (const char* p = val; *p; p++) {
        const char c = *p;
        if (in_str) {
            if (c == '\\' && p[1]) p++;
            else if (c == '"') in_str = false;
        } else if (c == '"') {
            in_str = true;
        } else if (c == '[' || c == '{') {
            depth++;
        } else if (c == ']' || c == '}') {
            if (--depth == 0) { end = p + 1; break; }
        }
    }
    if (!end) return BusSpan::Unbalanced;
    *n = (size_t)(end - val);
    return *n >= cap ? BusSpan::Oversize : BusSpan::Ok;
}

#endif /* BUS_VALUE_SPAN_H */
