/*
 * bus_head.h -- what an incoming MQTT message does with the three small texts at its head: "src" (who sent it), "type"
 * (what kind of message) and "scope" (read only when the topic has none).
 *
 * A text the reader refuses is never used, not even its head.  The rules, for every one of the three:
 *   - the field is missing, or is not a string: the default (type: "state"; src and scope: empty);
 *   - the text is refused (it does not end, has an escape JSON does not have or one the board cannot hold, is not
 *     well-formed UTF-8, or does not fit the room): the message is dropped whole and counted by the caller;
 *   - one exception: a "src" that is too long.  The board's own id is shorter than the room of src (kBusHeadSrcCap),
 *     so such a src is never this board; the message goes on as one from another sender, with an empty src;
 *   - a well-formed type nobody knows is dropped, and not counted.
 * The text of a field is in the buffer given only when the answer is Use.
 *
 * Pure C++ (no ESP-IDF), run by native_bus_head.  bus_mqtt.cpp's handle_data keeps the order (own-echo check, type,
 * scope, name) and asks this file for every decision.
 */
#ifndef BUS_HEAD_H
#define BUS_HEAD_H

#include <cstddef>
#include <cstdint>
#include <cstring>

#include "bus_json_text.h"
#include "bus_wire_codes.h"

enum class BusHeadField : uint8_t { Src, Type, Scope };

enum class BusHeadSay : uint8_t {
    Use,       /* go on with the text in the buffer */
    Refused,   /* drop the message whole and count it: `field` and `why` say what was refused */
    Unknown,   /* a type that is well-formed and that nobody knows: drop the message, do not count it */
};

struct BusHeadAnswer {
    BusHeadSay say;
    BusHeadField field;
    BusJsonRead why;       /* the reason, when say is Refused (also TooLong of a type or a scope) */
};

/* The room of src and of type, in bytes with the terminator.  The board's own id (s_client_id, 32 bytes) fits src. */
static constexpr size_t kBusHeadSrcCap = 48;
static constexpr size_t kBusHeadTypeCap = 24;

static inline BusHeadAnswer bus_head_answer(BusHeadSay say, BusHeadField field, BusJsonRead why) {
    BusHeadAnswer a = { say, field, why };
    return a;
}

/* The sender: `lit` is the pointer at the value of "src" (null when there is none). */
inline BusHeadAnswer bus_head_src(const char* lit, char* src, size_t cap) {
    if (!src || cap == 0) return bus_head_answer(BusHeadSay::Refused, BusHeadField::Src, BusJsonRead::TooLong);
    src[0] = '\0';
    const BusJsonRead r = bus_json_read(lit, src, cap);
    if (r == BusJsonRead::Ok || r == BusJsonRead::NotString || r == BusJsonRead::TooLong)
        return bus_head_answer(BusHeadSay::Use, BusHeadField::Src, r);
    return bus_head_answer(BusHeadSay::Refused, BusHeadField::Src, r);
}

/* The kind of message: `lit` is the pointer at the value of "type".  cap must hold "state". */
inline BusHeadAnswer bus_head_type(const char* lit, char* name, size_t cap, BusMessageType* out) {
    if (!name || cap < 6) return bus_head_answer(BusHeadSay::Refused, BusHeadField::Type, BusJsonRead::TooLong);
    memcpy(name, "state", 6);
    const BusJsonRead r = bus_json_read(lit, name, cap);
    if (r != BusJsonRead::Ok && r != BusJsonRead::NotString)
        return bus_head_answer(BusHeadSay::Refused, BusHeadField::Type, r);
    if (!bus_message_type_from_name(name, out))
        return bus_head_answer(BusHeadSay::Unknown, BusHeadField::Type, r);
    return bus_head_answer(BusHeadSay::Use, BusHeadField::Type, r);
}

/* The scope, for a message whose topic names none: `lit` is the pointer at the value of "scope". */
inline BusHeadAnswer bus_head_scope(const char* lit, char* scope, size_t cap) {
    if (!scope || cap == 0) return bus_head_answer(BusHeadSay::Refused, BusHeadField::Scope, BusJsonRead::TooLong);
    scope[0] = '\0';
    const BusJsonRead r = bus_json_read(lit, scope, cap);
    if (r == BusJsonRead::Ok || r == BusJsonRead::NotString)
        return bus_head_answer(BusHeadSay::Use, BusHeadField::Scope, r);
    return bus_head_answer(BusHeadSay::Refused, BusHeadField::Scope, r);
}

#endif /* BUS_HEAD_H */
