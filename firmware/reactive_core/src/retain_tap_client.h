/*
 * retain_tap_client.h — [SPEC:CXC-HAL] [CXC-HAL-RELAY-ACTUATOR]
 * Arduino side of mqtt_publish_mark.h; needs Client.h (Arduino core).
 */

#ifndef RETAIN_TAP_CLIENT_H
#define RETAIN_TAP_CLIENT_H

#include <Client.h>
#include <IPAddress.h>

#include "mqtt_publish_mark.h"

/* --- The socket as PubSubClient reads it, with the MQTT framing watched ----
 * PubSubClient 2.8 keeps the RETAIN bit of an incoming PUBLISH in a private
 * buffer and never gives it to its callback.  This class sits between the
 * socket and the library, forwards every call and feeds each byte the library
 * reads to an MqttPublishMark (mqtt_publish_mark.h, host-tested), so the
 * callback can ask whether the message it got is the broker's stored copy.
 * It changes no byte and no timing of what the library sends or reads. */
class RetainTapClient : public Client {
public:
    explicit RetainTapClient(Client& c) : _c(c) {}
    int connect(IPAddress ip, uint16_t port) override { _m.reset(); return _c.connect(ip, port); }
    int connect(const char* host, uint16_t port) override { _m.reset(); return _c.connect(host, port); }
    size_t write(uint8_t b) override { return _c.write(b); }
    size_t write(const uint8_t* buf, size_t n) override { return _c.write(buf, n); }
    int available() override { return _c.available(); }
    int read() override { int b = _c.read(); if (_watch && b >= 0) _m.feed((uint8_t)b); return b; }
    int read(uint8_t* buf, size_t n) override {
        int got = _c.read(buf, n);
        if (_watch && got > 0) _m.feed(buf, (size_t)got);
        return got;
    }
    int peek() override { return _c.peek(); }
    void flush() override { _c.flush(); }
    void stop() override { _m.reset(); _c.stop(); }
    uint8_t connected() override { return _c.connected(); }
    operator bool() override { return (bool)_c; }
    /* Watch the framing only on a board that has a relay bank (the shell turns
     * it on when the config names one); off, the class only forwards. */
    void watch(bool on) { _watch = on; _m.reset(); }
    /* for the callback of the PUBLISH the library has just read */
    ArrivalOrigin origin(size_t topic_len, size_t payload_len) const {
        return _watch ? _m.origin(topic_len, payload_len) : ArrivalOrigin::Unknown;
    }
private:
    Client& _c;
    MqttPublishMark _m;
    bool _watch = false;
};

#endif /* RETAIN_TAP_CLIENT_H */
