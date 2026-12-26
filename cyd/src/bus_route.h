/*
 * bus_route.h -- where one bus event goes, in one place that the host tests run.
 *
 * The order in which a received event meets its consumers was written out in each of the files that run on the chip:
 * the three transports (what a null, an empty value or an unknown does on arrival), and the four drains that hand an
 * event on (main.cpp's boot drain and scene drain, qualia_main.cpp, gauge_main.cpp).  The order matters:
 *
 *   - a control consumer (restart, transport, announce, config source, binding, heartbeat, asset reload) asks about a
 *     VALUE.  A null is no value.  One that reached the binding consumer would be answered with a false
 *     "bus REFUSED (non-string value)" on the status name, so a null goes to the scene alone, before any of them;
 *   - the receive-time intercepts of a transport (restart, binding, binding echo) are skipped for a null, for the same
 *     reason;
 *   - the freshness receiver counts a null as a word from its publisher (the peer is alive), before anything else;
 *   - the empty value of a state message on UART and CAN is a null; of any other type it is a drop;
 *   - a text that does not fit a frame is counted and said, not sent.
 *
 * bus_route() answers the first four for one event; bus_empty_is_null() the fourth; bus_send_text() the last.  The
 * chip code calls exactly these, so a test that fails when one is wrong is a test of the code that runs.  Pure C++
 * (no ESP-IDF); run by native_bus_route.
 */
#ifndef BUS_ROUTE_H
#define BUS_ROUTE_H

#include <cstddef>
#include <cstdint>

#include "bus_frame.h"
#include "bus_text_refusal.h"
#include "bus_transport.h"

/* the places an event is decided in */
enum class BusStage : uint8_t {
    Receive,      /* a transport's rx path, before the event is queued (bus_mqtt.cpp, bus_uart.cpp, bus_can.cpp) */
    BootDrain,    /* main.cpp drain_control_plane: before there is a scene; only the control consumers can act */
    SceneDrain,   /* main.cpp and qualia_main.cpp drain_bus: control consumers, then the scene */
    GaugeDrain,   /* gauge_main.cpp drain_bus: control consumers, then a needle */
};

/* what the freshness receiver is told about the event first */
enum class BusFresh : uint8_t {
    Nothing,      /* this stage does not tell it */
    Unknown,      /* freshness_note_wire_unknown: the publisher says "alive, and I do not know" */
    Arrival,      /* freshness_note_arrival: a word from its publisher (a null counts) */
};

/* where the event goes next */
enum class BusDest : uint8_t {
    Stop,         /* nowhere: the event is finished here */
    SceneNull,    /* to the scene as a null, and to no control consumer; at Receive: queued as it is, no intercept asked */
    Sieve,        /* the control consumers are asked in their order, then the scene (or the needle) */
};

struct BusRoute {
    BusFresh fresh;
    BusDest dest;
};

/* The route of one event.  `unknown` is BusEvent::unknown, `kind` its kind.
 * Facts the table below pins (bus_route_selftest.cpp):
 *   - an unknown is told to freshness and stops, at the stages that tell freshness (it is never a value);
 *   - a null is told to freshness as an arrival, and goes to the scene alone (SceneDrain), or nowhere: GaugeDrain (a
 *     needle has no declared value to go back to) and BootDrain (no scene yet);
 *   - at Receive a null skips the intercepts (SceneNull), anything else is intercepted (Sieve);
 *   - BootDrain and Receive tell freshness nothing and do not look at `unknown`. */
inline BusRoute bus_route(BusStage stage, bool unknown, BusEvent::Kind kind) {
    const bool is_null = (kind == BusEvent::Kind::Null);
    switch (stage) {
        case BusStage::Receive:
            return {BusFresh::Nothing, is_null ? BusDest::SceneNull : BusDest::Sieve};
        case BusStage::BootDrain:
            return {BusFresh::Nothing, is_null ? BusDest::Stop : BusDest::Sieve};
        case BusStage::SceneDrain:
            if (unknown) return {BusFresh::Unknown, BusDest::Stop};
            return {BusFresh::Arrival, is_null ? BusDest::SceneNull : BusDest::Sieve};
        case BusStage::GaugeDrain:
            if (unknown) return {BusFresh::Unknown, BusDest::Stop};
            return {BusFresh::Arrival, is_null ? BusDest::Stop : BusDest::Sieve};
    }
    return {BusFresh::Nothing, BusDest::Stop};
}

/* An empty value (UART/CAN: no value bytes; MQTT: `"val": null`) is a null on a state message and means nothing on any
 * other type. */
inline bool bus_empty_is_null(BusMessageType type) { return type == BusMessageType::State; }

/* A text for a framed wire: true when it fits, with its encoded bytes in out[0..*n).  False when it is longer than the
 * room of `out`: nothing is written, the refusal is counted in `refused`, and *say tells whether its log line is to be
 * written now (the first, then one in 10 s). */
inline bool bus_send_text(BusTextRefusals& refused, int64_t now_us, const char* value, uint8_t* out, size_t cap,
                          size_t* n, bool* say) {
    if (say) *say = false;
    if (n) *n = 0;
    const size_t got = bus_value_encode_str(value, out, cap);
    if (got) {
        if (n) *n = got;
        return true;
    }
    const bool s = refused.note(now_us);
    if (say) *say = s;
    return false;
}

#endif /* BUS_ROUTE_H */
