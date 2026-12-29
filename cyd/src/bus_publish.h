/*
 * bus_publish.h -- what a caller hands to BusTransport::publish, and what it is told back.
 *
 * A BusPublish names one message of type State or Event with its own fields: a state may carry any one JSON value
 * (an object too), may be retained, and a retained one may carry an age limit; an event carries a short tag and a JSON
 * object.  The text builder and the checks are in bus_mqtt_build.h; this header holds the two types so the transport
 * seam (bus_transport.h) can name them.  Pure C++ (no ESP-IDF).
 */
#ifndef BUS_PUBLISH_H
#define BUS_PUBLISH_H

#include <cstdint>

#include "bus_wire_codes.h"

struct BusPublish {
    const char* ns = nullptr;               /* 1 to 95 bytes, UTF-8, no + or # */
    BusMessageType type = BusMessageType::State;   /* State or Event; any other type is refused */
    const char* val_json = nullptr;         /* State: one whole JSON value as text; null leaves "val" out. Not for an Event. */
    const char* evt = nullptr;              /* Event: the tag, 1 to 23 bytes, UTF-8, escaped by the builder. Not for a State. */
    const char* data_json = nullptr;        /* Event: one JSON object as text; null leaves "data" out. Not for a State. */
    bool retain = false;                    /* a State may be retained (the broker keeps it for later subscribers); an Event with retain set is refused */
    uint32_t expiry_s = 0;                  /* the age limit in seconds, written as "exp" on a retained State; 0 leaves it out; on any other message it is refused */
};

/* What publish() tells the caller.  Handed means the client took the message; a message at QoS 1 is then the client's
 * to deliver, and nothing here says it reached the broker or a subscriber. */
enum class BusSend : uint8_t {
    Refused = 0,       /* this board did not build or send it: the message breaks a rule, does not fit, or this transport has no publish */
    NotConnected,      /* the message is well formed and the client is not connected (or not started): nothing was sent */
    ClientDeclined,    /* the client was asked and said no (its queue is full or it failed) */
    Handed,            /* the client took it */
};

#endif /* BUS_PUBLISH_H */
