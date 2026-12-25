/*
 * bus_mqtt_json_selftest.cpp -- the MQTT sender builds a whole message or builds none (env native_mqtt_json).
 *
 * The payload buffer of a state publish holds 256 bytes and its topic 128.  A value or a name that does not fit must be
 * seen (bus_fits), never cut: the checks below build real messages at the edge, read them back, and check that the
 * decision and the refusal count are the ones bus_mqtt.cpp acts on.
 *
 *   pio run -e native_mqtt_json && .pio/build/native_mqtt_json/program      Exit 0 = every check passed.
 */
#include "bus_mqtt_json.h"
#include "bus_text_refusal.h"

#include <cstdio>
#include <cstring>
#include <string>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static const char* kSrc = "cyd-display";

/* the length of the message with a value of `len` bytes, for the namespace ns: the room left is 255 - this + len */
static int fixed_part(const char* ns) {
    char b[512];
    return bus_mqtt_state_text(b, sizeof b, ns, "", kSrc, 1);
}

int main() {
    const char* ns = "_device/cyd-display/status";
    const int fixed = fixed_part(ns);
    const size_t room = 255 - (size_t)fixed;      /* the longest value that is sent whole */
    CHECK(fixed > 0 && room > 100 && room < 255);

    /* a value that fits: the message is whole JSON that ends with its closing brace and holds the value */
    for (size_t len : {(size_t)0, (size_t)1, room - 1, room}) {
        char payload[256];
        std::string v(len, 'v');
        const int n = bus_mqtt_state_text(payload, sizeof payload, ns, v.c_str(), kSrc, 7);
        CHECK(bus_fits(n, sizeof payload) && (size_t)n == strlen(payload));
        CHECK(payload[n - 1] == '}' && strstr(payload, ("\"val\":\"" + v + "\",").c_str()) && strstr(payload, "\"seq\":7}"));
    }
    /* one byte over the room: not a whole message (what snprintf wrote is cut, its end is gone) */
    for (size_t len : {room + 1, room + 2, (size_t)400}) {
        char payload[256];
        std::string v(len, 'v');
        const int n = bus_mqtt_state_text(payload, sizeof payload, ns, v.c_str(), kSrc, 7);
        CHECK(!bus_fits(n, sizeof payload));
        CHECK(n == fixed + (int)len);                                   /* the size it wanted, for the line */
        CHECK(payload[strlen(payload) - 1] != '}');                      /* what was written has lost its end */
    }
    /* the number message: %.10g, and its edge is the name's length */
    {
        char payload[256];
        int n = bus_mqtt_state_number(payload, sizeof payload, ns, 87.3, kSrc, 9);
        CHECK(bus_fits(n, sizeof payload) && strstr(payload, "\"val\":87.3,"));
        n = bus_mqtt_state_number(payload, sizeof payload, ns, 4294967295.0, kSrc, 9);
        CHECK(bus_fits(n, sizeof payload) && strstr(payload, "\"val\":4294967295,"));      /* every 32-bit integer stays exact */
        std::string longns(300, 'n');
        n = bus_mqtt_state_number(payload, sizeof payload, longns.c_str(), 1, kSrc, 9);
        CHECK(!bus_fits(n, sizeof payload));
    }
    /* the topic: prefix, /global/, name; the name that fills the buffer is whole, one more is a different topic */
    {
        char topic[128];
        const char* prefix = "composeio";
        const size_t fits = 127 - strlen(prefix) - strlen("/global/");
        std::string a(fits, 'a'), b(fits + 1, 'a');
        int n = bus_mqtt_topic(topic, sizeof topic, prefix, a.c_str());
        CHECK(bus_fits(n, sizeof topic) && !strcmp(topic, (std::string("composeio/global/") + a).c_str()));
        n = bus_mqtt_topic(topic, sizeof topic, prefix, b.c_str());
        CHECK(!bus_fits(n, sizeof topic));
        n = bus_mqtt_topic(topic, sizeof topic, prefix, "a/b");
        CHECK(bus_fits(n, sizeof topic) && !strcmp(topic, "composeio/global/a/b"));
    }
    /* bus_fits at its edges */
    CHECK(bus_fits(0, 1) && !bus_fits(1, 1) && bus_fits(255, 256) && !bus_fits(256, 256) && !bus_fits(-1, 256));
    /* both parts: the message is looked at first, then the topic; the numbers handed back are those of the part that
     * failed; each refusal is counted, and the first is said */
    {
        int needed = 0; size_t rm = 0; bool say = true;
        BusTextRefusals r;
        CHECK(bus_mqtt_send_ok(r, 1000, 100, 256, 50, 128, &needed, &rm, &say) && !say && r.total == 0);
        CHECK(!bus_mqtt_send_ok(r, 1000, 256, 256, 50, 128, &needed, &rm, &say) && needed == 256 && rm == 255 && say && r.total == 1);
        CHECK(!bus_mqtt_send_ok(r, 2000, 100, 256, 128, 128, &needed, &rm, &say) && needed == 128 && rm == 127 && !say && r.total == 2);
        CHECK(!bus_mqtt_send_ok(r, 3000, 300, 256, 200, 128, &needed, &rm, &say) && needed == 300 && rm == 255 && !say && r.total == 3);
        CHECK(!bus_mqtt_send_ok(r, 1000 + kBusRefusalLogIntervalUs, -1, 256, 10, 128, nullptr, nullptr, &say) && say && r.total == 4);
        CHECK(bus_mqtt_send_ok(r, 5, 10, 256, 10, 128, nullptr, nullptr, nullptr) && r.total == 4);     /* sending counts nothing */
    }
    /* the refusal rule: counted every time, said first and then one in 10 s */
    {
        BusTextRefusals r; int said = 0, needed = 0; size_t rm = 0;
        for (int i = 0; i < 50; i++) { bool say = false; bus_mqtt_send_ok(r, 1000 + i * 100000LL, 999, 256, 10, 128, &needed, &rm, &say); said += say; }
        CHECK(r.total == 50 && said == 1);
        bool say = false;
        bus_mqtt_send_ok(r, 1000 + kBusRefusalLogIntervalUs, 999, 256, 10, 128, &needed, &rm, &say);
        CHECK(r.total == 51 && say);
    }
    printf("native_mqtt_json: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
