/*
 * bus_head.h -- what an incoming MQTT message does with the three small texts at its head: "src" (who sent it), "type"
 * (what kind of message) and "scope" (read only when the topic has none), and the one step that decides and counts.
 *
 * A text the reader refuses is never used, not even its head.  The rules, for every one of the three:
 *   - the field is missing, or is not a string: the default (type: "state"; src and scope: empty);
 *   - the text is refused (it does not end, has an escape JSON does not have or one the board cannot hold, is not
 *     well-formed UTF-8, or does not fit the room): the message is dropped whole, and bus_head_decide (below)
 *     counts it once;
 *   - one exception: a "src" that is too long.  The board's own id is shorter than the room of src (kBusHeadSrcCap),
 *     so such a src is never this board; the message goes on as one from another sender, with an empty src.  The
 *     reader takes the text from left to right: a bad escape, a backslash at the end of the payload, or a payload that
 *     ends before the closing quote, met before the room is full or just as it has been filled (47 bytes), refuses the
 *     src as for any other field; a src that passes the room first (a 48th plain byte, or a good escape that would
 *     decode past byte 47) goes on, whatever follows; bytes that are not UTF-8 are judged only when the text has ended
 *     inside the room (pinned at 46, 47 and 48 bytes in bus_head_selftest.cpp);
 *   - a well-formed type nobody knows is dropped, and not counted.
 * The text of a field is in the buffer given only when the answer is Use.
 *
 * Pure C++ (no ESP-IDF), run by native_bus_head.  bus_head_decide at the end is the step for the head of a message: it
 * owns the order (own echo with its confirm exception, type, scope) and counts a refused message exactly once, in the
 * BusTextRefusals it is given, and not at all otherwise.  bus_mqtt_read.h calls it, then reads the name and the value;
 * bus_mqtt.cpp's handle_data calls that.
 */
#ifndef BUS_HEAD_H
#define BUS_HEAD_H

#include <cstddef>
#include <cstdint>
#include <cstring>

#include "bus_json_text.h"
#include "bus_mqtt_json.h"
#include "bus_name.h"
#include "bus_text_refusal.h"
#include "bus_wire_codes.h"

/* The first three are read by bus_head_decide; Ns and Val are read by bus_mqtt_read (bus_mqtt_read.h), which names its refusals the same way. */
enum class BusHeadField : uint8_t { Src, Type, Scope, Ns, Val };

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
/* The room of a scope, terminator included: the same as the scope of an event (static_assert in bus_mqtt.cpp). */
static constexpr size_t kBusHeadScopeCap = 12;
/* How much of a topic is looked at for its scope: the first 127 bytes. */
static constexpr size_t kBusHeadTopicLook = 127;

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

/* A "val" text that does not become a value: it is dropped whole in every case but Ok, and counted in every case but
 * NotString (which cannot arrive here: the caller has seen the quote).  Unterminated counts like the rest. */
inline bool bus_val_counts(BusJsonRead got) {
    return got == BusJsonRead::TooLong || got == BusJsonRead::BadEscape || got == BusJsonRead::BadText ||
           got == BusJsonRead::Unterminated;
}

/* The scope the topic carries: the text between its first and its second '/', when it is not empty, cut to the room
 * of a scope.  The first kBusHeadTopicLook bytes of the topic are looked at, up to a NUL.  False when the topic has none. */
inline bool bus_head_topic_scope(const char* topic, int topic_len, char* out, size_t cap) {
    if (!topic || topic_len <= 0 || !out || cap == 0) return false;
    const size_t look = (size_t)topic_len < kBusHeadTopicLook ? (size_t)topic_len : kBusHeadTopicLook;
    size_t first = look, second = look;
    for (size_t i = 0; i < look && topic[i]; i++) {
        if (topic[i] != '/') continue;
        if (first == look) first = i;
        else { second = i; break; }
    }
    if (second >= look || second <= first + 1) return false;
    size_t m = second - (first + 1);
    if (m > cap - 1) m = cap - 1;
    memcpy(out, topic + first + 1, m);
    out[m] = '\0';
    return true;
}

/* What handle_data gives the step.  `payload` is the message, terminated; `topic` is topic_len bytes, not terminated.
 * `own_id` is the board's own id, `confirm_ns` the name of the confirm topic ("" or null when there is none). */
struct BusHeadIn {
    const char* payload;
    const char* topic;
    int topic_len;
    const char* own_id;
    const char* confirm_ns;
};

enum class BusHeadGo : uint8_t { GoOn, Drop };

/* What the step answers.
 *   go == GoOn: `type` and `scope` are the message's (scope is the topic's, else the payload's, else empty).
 *   go == Drop: drop the message.  `refused` says it was a refused text, counted once in the BusTextRefusals given;
 *               `field` and `why` say which and why, and `log_due` that the line is to be written now (the first
 *               refusal, then one in 10 s).  A drop with refused false (the board's own echo, a type nobody knows, a
 *               type that is no state and no heartbeat) is not counted and has no line. */
struct BusHeadResult {
    BusHeadGo go;
    bool refused;
    bool log_due;
    BusHeadField field;
    BusJsonRead why;
    BusMessageType type;
    char scope[kBusHeadScopeCap];
};

/* true when the name of the message (the payload's, else the topic's) is the confirm name */
inline bool bus_head_name_is_confirm(const BusHeadIn& in) {
    if (!in.confirm_ns || !in.confirm_ns[0]) return false;
    char probe[kBusNameBytes];
    const BusNsFrom from = bus_ns_resolve(bus_json_value(in.payload, "ns"), in.topic, in.topic_len, probe, sizeof(probe));
    return (from == BusNsFrom::Payload || from == BusNsFrom::Topic) && strcmp(probe, in.confirm_ns) == 0;
}

static inline void bus_head_refuse(const BusHeadAnswer& a, BusTextRefusals& refused, int64_t now_us, BusHeadResult& out) {
    out.go = BusHeadGo::Drop;
    out.refused = true;
    out.field = a.field;
    out.why = a.why;
    out.log_due = refused.note(now_us);
}

/*
 * Decide the head of one message, and count it when it is refused.  The order is fixed here:
 *   1. src.  A refused src (not one that is only too long) is dropped and counted.
 *   2. The own echo: a src that is this board's own id is dropped, not counted, except on the confirm name, whose
 *      round trip through the broker the board needs.
 *   3. type.  A refused type is dropped and counted; a type nobody knows, or one that is neither a state nor a
 *      heartbeat, is dropped and not counted.
 *   4. scope, only when the topic carries none.  A refused scope is dropped and counted.
 * The room of every text is the step's own (kBusHeadSrcCap, kBusHeadTypeCap, kBusHeadScopeCap).
 */
inline void bus_head_decide(const BusHeadIn& in, BusTextRefusals& refused, int64_t now_us, BusHeadResult& out) {
    out.go = BusHeadGo::Drop;
    out.refused = false;
    out.log_due = false;
    out.field = BusHeadField::Src;
    out.why = BusJsonRead::Ok;
    out.type = BusMessageType::State;
    out.scope[0] = '\0';

    char src[kBusHeadSrcCap];
    const BusHeadAnswer a_src = bus_head_src(bus_json_value(in.payload, "src"), src, sizeof(src));
    if (a_src.say == BusHeadSay::Refused) { bus_head_refuse(a_src, refused, now_us, out); return; }
    if (in.own_id && strcmp(src, in.own_id) == 0 && !bus_head_name_is_confirm(in)) return;

    char type[kBusHeadTypeCap];
    BusMessageType mtype = BusMessageType::State;
    const BusHeadAnswer a_type = bus_head_type(bus_json_value(in.payload, "type"), type, sizeof(type), &mtype);
    if (a_type.say == BusHeadSay::Refused) { bus_head_refuse(a_type, refused, now_us, out); return; }
    if (a_type.say == BusHeadSay::Unknown) return;
    if (mtype != BusMessageType::State && mtype != BusMessageType::Heartbeat) return;

    char scope[kBusHeadScopeCap];
    scope[0] = '\0';
    if (!bus_head_topic_scope(in.topic, in.topic_len, scope, sizeof(scope))) {
        const BusHeadAnswer a_scope = bus_head_scope(bus_json_value(in.payload, "scope"), scope, sizeof(scope));
        if (a_scope.say == BusHeadSay::Refused) { bus_head_refuse(a_scope, refused, now_us, out); return; }
    }
    out.type = mtype;
    memcpy(out.scope, scope, sizeof(scope));
    out.go = BusHeadGo::GoOn;
}

#endif /* BUS_HEAD_H */
