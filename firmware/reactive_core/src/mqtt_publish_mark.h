/*
 * mqtt_publish_mark.h — which PUBLISH is the broker's stored copy?
 * [SPEC:CXC-HAL] [CXC-HAL-RELAY-ACTUATOR]
 *
 * PubSubClient 2.8 hands its callback (topic, payload, length) and keeps the
 * first byte of the packet, where the RETAIN bit is, in a private buffer.  This
 * class sees the same byte stream the library reads (the shell puts it between
 * the socket and the library, see RetainTapClient in controller_main.cpp),
 * follows the MQTT 3.1.1 framing (fixed header byte, remaining length of 1 to
 * 4 bytes, body) and keeps the header byte of the last whole packet.
 *
 * Why the bit is a sure mark: MQTT 3.1.1 3.3.1.3 says the server sets RETAIN to 1
 * on a PUBLISH it sends because a new subscription was made, and to 0 on a PUBLISH
 * it sends to an established subscription, whatever the flag was when it received
 * it.  So a copy handed over at a subscribe has the bit, a speed set by someone
 * later does not, however late the broker is with the copy.
 *
 * It never guesses.  When the bytes it saw do not fit what the library says it
 * has read (a packet cut short, a length that does not add up, a packet that
 * is not a PUBLISH) the answer is Unknown, and the actuator treats Unknown as
 * stored.
 *
 * PURE C++, no Arduino: host-tested with the bytes cut at every place.
 */

#ifndef MQTT_PUBLISH_MARK_H
#define MQTT_PUBLISH_MARK_H

#include <cstddef>
#include <cstdint>

enum class ArrivalOrigin : uint8_t {
    Live,      /* the server sent it to an established subscription: a new message */
    Stored,    /* RETAIN = 1: the broker's stored copy, handed over at a subscribe  */
    Unknown    /* the mark could not be read with certainty                         */
};

class MqttPublishMark {
public:
    /* A new connection (or a stopped one): nothing is known. */
    void reset() { *this = MqttPublishMark(); }

    /* One byte the library read from the socket, in the order it read it. */
    void feed(uint8_t b) {
        switch (_st) {
        case Header:
            _hdr = b; _rem = 0; _mult = 1; _len_bytes = 0; _st = Length;
            break;
        case Length:
            _rem += (uint32_t)(b & 0x7F) * _mult;
            _mult *= 128u;
            _len_bytes++;
            if (b & 0x80) {
                if (_len_bytes >= 4) { _st = Header; _have = false; }   /* malformed */
            } else if (_rem == 0) {
                finish();
            } else {
                _left = _rem; _st = Body;
            }
            break;
        case Body:
            if (--_left == 0) finish();
            break;
        }
    }

    void feed(const uint8_t* p, size_t n) { for (size_t i = 0; i < n; i++) feed(p[i]); }

    /* Called from the library's callback for the PUBLISH it has just read:
     * topic_len is the topic's length in bytes, payload_len the length the
     * library hands the callback.  The packet's remaining length must equal
     * 2 + topic + (2 if QoS 1) + payload, or the answer is Unknown. */
    ArrivalOrigin origin(size_t topic_len, size_t payload_len) const {
        if (!_have || _st != Header) return ArrivalOrigin::Unknown;
        if ((_done_hdr & 0xF0) != 0x30) return ArrivalOrigin::Unknown;     /* not a PUBLISH */
        const unsigned qos = (_done_hdr >> 1) & 3u;
        if (qos > 1) return ArrivalOrigin::Unknown;
        const uint32_t want = (uint32_t)(2 + topic_len + (qos ? 2 : 0) + payload_len);
        if (_done_rem != want) return ArrivalOrigin::Unknown;
        return (_done_hdr & 1) ? ArrivalOrigin::Stored : ArrivalOrigin::Live;
    }

private:
    void finish() {
        _done_hdr = _hdr; _done_rem = _rem; _have = true; _st = Header;
    }

    enum State : uint8_t { Header, Length, Body };
    State _st = Header;
    uint8_t _hdr = 0;
    uint32_t _rem = 0, _mult = 1, _left = 0;
    uint8_t _len_bytes = 0;
    bool _have = false;
    uint8_t _done_hdr = 0;
    uint32_t _done_rem = 0;
};

#endif /* MQTT_PUBLISH_MARK_H */
