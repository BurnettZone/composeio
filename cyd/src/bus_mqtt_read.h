/*
 * bus_mqtt_read.h -- one incoming MQTT message, from its payload to the event the board stores: the one step that
 * bus_mqtt.cpp's handle_data calls, as pure C++ so that the host runs it whole.
 *
 * The step runs bus_head_decide (the sender, the kind and the scope), then bus_ns_resolve (the name), then reads the
 * value, in that order, into the event it is given.  It decides what is dropped, and counts each refused message once
 * in the BusTextRefusals it is given and nothing else; the line to write is the caller's, and the step only says when
 * it is due.  What it does with a value:
 *   - no "val" in the message: dropped, not counted;
 *   - a string: the event's text.  One that does not fit the event's room (STR - 1 bytes), has an escape the reader
 *     cannot take, is not UTF-8 or does not end: dropped and counted.  (The reader's NotString cannot arrive: the
 *     value begins with a quote.)
 *   - true, false: a bool; a text that only begins with "true" or "false" is read as that bool, as it always was.
 *   - null: a state of nothing set, for a state only; a null of any other kind of message is dropped, not counted;
 *   - [ or {: the balanced bracket text, verbatim, as a string.  One whose brackets never close is dropped and NOT
 *     counted (it is not a text); one that does not fit the event's room is dropped and counted;
 *   - anything else: a number as strtod reads it; no digits at all: dropped, not counted.
 * The event is written only when the message goes on, beginning with a clean slate (memset); a message dropped at the
 * head leaves it as it was, and one dropped later leaves it partly written: its content is then not to be used.
 */
#ifndef BUS_MQTT_READ_H
#define BUS_MQTT_READ_H

#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>

#include "bus_head.h"
#include "bus_name.h"
#include "bus_route.h"
#include "bus_text_refusal.h"
#include "bus_transport.h"
#include "bus_value_span.h"

/* What the step answers.
 *   go == GoOn: the event is whole: hand it on.
 *   go == Drop: drop the message.  `refused` says it was a refused text, counted once in the BusTextRefusals given;
 *               `field` says which (Src, Type, Scope, Ns, Val), `why` the reason of a text (Val: TooLong also for a
 *               structured value that is over the room), `ns_why` the reason of a name (TooLong or Unreadable), and
 *               `log_due` that its line is to be written now (the first refusal, then one in 10 s).  A drop with
 *               refused false is not counted and has no line. */
struct BusReadResult {
    BusHeadGo go;
    bool refused;
    bool log_due;
    BusHeadField field;
    BusJsonRead why;
    BusNsFrom ns_why;
};

static inline void bus_read_drop(BusReadResult& out) {
    out.go = BusHeadGo::Drop;
    out.refused = false;
    out.log_due = false;
}

/* count one refused text: once, in `refused`; `log_due` is that counter's answer */
static inline void bus_read_refuse(BusHeadField field, BusJsonRead why, BusNsFrom ns_why, BusTextRefusals& refused,
                                   int64_t now_us, BusReadResult& out) {
    out.go = BusHeadGo::Drop;
    out.refused = true;
    out.field = field;
    out.why = why;
    out.ns_why = ns_why;
    out.log_due = refused.note(now_us);
}

/*
 * Read one message into `ev` (see the top of this file).  `ev` is the caller's, large and static on the chip; the step
 * has no large local.  The room of the event's name and scope are those bus_name.h and bus_head.h give; the room of
 * its text is STR.
 */
template <int STR>
inline void bus_mqtt_read(const BusHeadIn& in, BusTextRefusals& refused, int64_t now_us, BusEventT<STR>& ev,
                          BusReadResult& out) {
    static_assert(sizeof(ev.ns) == kBusNameBytes, "the event holds a name in the room bus_name.h gives it");
    static_assert(sizeof(ev.scope) == kBusHeadScopeCap, "the event holds a scope in the room bus_head.h gives it");
    typedef typename BusEventT<STR>::Kind Kind;
    out.field = BusHeadField::Src;
    out.why = BusJsonRead::Ok;
    out.ns_why = BusNsFrom::Payload;
    bus_read_drop(out);

    {
        BusHeadResult head;
        bus_head_decide(in, refused, now_us, head);
        if (head.go == BusHeadGo::Drop) {
            out.refused = head.refused;
            out.log_due = head.log_due;
            out.field = head.field;
            out.why = head.why;
            return;
        }
        memset(&ev, 0, sizeof(ev));
        ev.type = head.type;
        memcpy(ev.scope, head.scope, sizeof(ev.scope));
    }

    /* the name: the payload's wins, else the topic's; one that is too long or cannot be read is refused */
    {
        const BusNsFrom from = bus_ns_resolve(bus_json_value(in.payload, "ns"), in.topic, in.topic_len, ev.ns, sizeof(ev.ns));
        if (from == BusNsFrom::TooLong || from == BusNsFrom::Unreadable) {
            bus_read_refuse(BusHeadField::Ns, BusJsonRead::Ok, from, refused, now_us, out);   /* never kept cut */
            return;
        }
        if (from == BusNsFrom::None) return;
    }

    const char* val = bus_json_value(in.payload, "val");
    if (!val) return;
    if (*val == '"') {
        const BusJsonRead got = bus_json_read(val, ev.str, sizeof(ev.str));
        if (got != BusJsonRead::Ok) {
            if (got == BusJsonRead::TooLong || bus_val_counts(got))
                bus_read_refuse(BusHeadField::Val, got, BusNsFrom::Payload, refused, now_us, out);
            return;
        }
        ev.kind = Kind::String;
    } else if (strncmp(val, "true", 4) == 0) {
        ev.kind = Kind::Bool;
        ev.b = true;
    } else if (strncmp(val, "false", 5) == 0) {
        ev.kind = Kind::Bool;
        ev.b = false;
    } else if (strncmp(val, "null", 4) == 0) {
        /* A null state: the publisher says "nothing set".  A null of any other message type means nothing. */
        if (!bus_empty_is_null(ev.type)) return;
        ev.kind = Kind::Null;
    } else if (*val == '[' || *val == '{') {
        size_t n = 0;
        const BusSpan sp = bus_structured_span(val, sizeof(ev.str), &n);
        if (sp == BusSpan::Unbalanced) return;     /* the brackets never close: not a text, not counted */
        if (sp == BusSpan::Oversize) {
            bus_read_refuse(BusHeadField::Val, BusJsonRead::TooLong, BusNsFrom::Payload, refused, now_us, out);
            return;
        }
        memcpy(ev.str, val, n);
        ev.str[n] = '\0';
        ev.kind = Kind::String;
    } else {
        char* end = nullptr;
        const double d = strtod(val, &end);
        if (end == val) return;                    /* nothing that reads as a number */
        ev.kind = Kind::Number;
        ev.num = d;
    }
    out.go = BusHeadGo::GoOn;
}

#endif /* BUS_MQTT_READ_H */
