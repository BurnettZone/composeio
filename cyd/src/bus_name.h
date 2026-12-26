/*
 * bus_name.h -- a namespace (a bus name) is kept whole in 96 bytes (95 and the terminator), or it is refused.
 *
 * A name that did not fit used to be kept cut: snprintf into a 96-byte buffer, or a read that stopped at the room and
 * fell back to the name in the topic.  The cut name is another name, and it can be the name of something else on the
 * board: a message for "a...x" (100 bytes) was delivered as a message for its first 95 bytes.  Nothing is cut now.
 * A name over the room is refused, counted with the other refused texts, and said once by the usual rule (the first,
 * then one line in 10 s): on MQTT when a message arrives with one, on UART and CAN when a subscription asks for one
 * (the wire of those two carries a hash, never a name, so a name is only ever received when it is subscribed).
 *
 * A name read from a message has to be well-formed UTF-8, have every JSON escape it holds understood, and end
 * (bus_json_text.h), or it is refused too.
 *
 * Pure C++ (no ESP-IDF), run by native_bus_name.
 */
#ifndef BUS_NAME_H
#define BUS_NAME_H

#include <cstddef>
#include <cstdint>
#include <cstring>

#include "bus_json_text.h"

/* The bytes a kept name takes, terminator included: 95 bytes of name. */
static constexpr size_t kBusNameBytes = 96;

/* true when `name` is whole in kBusNameBytes */
inline bool bus_name_whole(const char* name) { return name && strlen(name) < kBusNameBytes; }

enum class BusNsFrom : uint8_t {
    Payload,     /* the "ns" field of the message */
    Topic,       /* no usable "ns" field: what follows <prefix>/<scope>/ in the topic */
    None,        /* the message names nothing */
    TooLong,     /* the name has more than kBusNameBytes - 1 bytes: refused, whichever of the two held it */
    Unreadable,  /* the name has an escape that is not JSON, one that cannot be held, bytes that are not UTF-8, or no closing quote */
};

/*
 * The namespace of an MQTT message into `out` (cap bytes): the payload's "ns" field wins; when it is missing, empty or
 * not a string literal at all, the topic is used, whose first two segments (<prefix>/<scope>/) are not part of the name
 * (a name may hold '/' itself).  `payload_ns` is the pointer at the field's value (null when there is none); the topic is
 * `topic_len` bytes and is not terminated.
 *
 * A "ns" field that is a string literal and is refused is refused as a name, and the topic is NOT tried instead: it
 * would be the name of some other message.  Too long is TooLong; a bad escape, bytes that are not UTF-8, or a literal
 * with no closing quote is Unreadable.  `out` holds the name only for Payload and Topic.
 */
inline BusNsFrom bus_ns_resolve(const char* payload_ns, const char* topic, int topic_len, char* out, size_t cap) {
    if (!out || cap == 0) return BusNsFrom::None;
    out[0] = '\0';
    if (payload_ns) {
        const BusJsonRead r = bus_json_read(payload_ns, out, cap);
        if (r == BusJsonRead::Ok && out[0]) return BusNsFrom::Payload;
        if (r == BusJsonRead::TooLong) { out[0] = '\0'; return BusNsFrom::TooLong; }
        if (r == BusJsonRead::BadEscape || r == BusJsonRead::BadText || r == BusJsonRead::Unterminated) {
            out[0] = '\0';
            return BusNsFrom::Unreadable;
        }
        out[0] = '\0';       /* empty, or not a string (a number, null, a bracket): the topic is the name */
    }
    if (!topic || topic_len <= 0) return BusNsFrom::None;
    int slashes = 0, start = -1;
    for (int i = 0; i < topic_len; i++) {
        if (topic[i] == '/' && ++slashes == 2) { start = i + 1; break; }
    }
    if (start < 0 || start >= topic_len) return BusNsFrom::None;
    const size_t len = (size_t)(topic_len - start);
    if (len >= cap || len >= kBusNameBytes) return BusNsFrom::TooLong;
    if (!bus_utf8_valid(topic + start, len)) return BusNsFrom::Unreadable;
    memcpy(out, topic + start, len);
    out[len] = '\0';
    return BusNsFrom::Topic;
}

#endif /* BUS_NAME_H */
