/*
 * bus_mqtt_read_stream.h -- a fixed stream of generated MQTT messages, and the hash of what became of each, for
 * bus_mqtt_read (bus_mqtt_read.h).  Pure C++.
 *
 * The stream is deterministic: its own small random function (splitmix64), no std distribution, no clock, so every
 * compiler and library makes the same messages.  It has five classes, so that a red test says which one changed:
 *   0 well-formed messages (every field in order, or in another order, a value of every kind);
 *   1 well-formed messages, each cut at every length;
 *   2 well-formed messages with one byte changed (a quote, a backslash, a byte that is not UTF-8, a bracket, a NUL...);
 *   3 messages with a field missing, doubled, or a message nested in the value, and the fields in another order;
 *   4 long texts around every room (src 47/48, type 23/24, scope 11/12, name 95/96, a value of STR - 1 / STR bytes).
 * The outcome of one message is put into one text: go on or drop, how much the counter moved, whether a log line was
 * written, and for a message that goes on its name, kind, value, type and scope.  A number is written as its exact
 * bits (nan and inf as words); the stream only holds numbers that every correct strtod reads to the same double
 * (integers, halves, a hex float, 1e400 which is inf, nan, inf).  Running hashes (FNV-1a over those texts, one for
 * each class) are pinned in bus_mqtt_read_selftest.cpp.
 *
 * THE PINNED NUMBERS WERE MADE BY THE CHIP'S OWN handle_data AS IT WAS BEFORE bus_mqtt_read EXISTED (80a2968), run on
 * the host with this header: the same stream, the same text of outcome (what that function shows: posted, counter,
 * log lines, the event).  To make them again: build handle_data from bus_mqtt.cpp of that commit into a host harness
 * and call stream_run<STR> with a sink whose message() calls it.  Changing a pinned number is a decision about the
 * behaviour of the board, not a repair of the test.
 */
#ifndef BUS_MQTT_READ_STREAM_H
#define BUS_MQTT_READ_STREAM_H

#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "bus_transport.h"

struct StreamRng {
    uint64_t s;
    explicit StreamRng(uint64_t seed) : s(seed) {}
    uint64_t next() {
        uint64_t z = (s += 0x9E3779B97F4A7C15ULL);
        z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
        z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
        return z ^ (z >> 31);
    }
    size_t below(size_t n) { return (size_t)(next() % n); }
};

static constexpr int kStreamClasses = 5;

static inline uint64_t stream_fnv(uint64_t h, const void* p, size_t n) {
    const unsigned char* c = (const unsigned char*)p;
    for (size_t i = 0; i < n; i++) { h ^= c[i]; h *= 1099511628211ULL; }
    return h;
}
static const uint64_t kStreamHashStart = 1469598103934665603ULL;

/* add the outcome of one message to a running hash */
template <int STR>
inline uint64_t stream_outcome(uint64_t h, bool posted, unsigned counted, int lines, const BusEventT<STR>* ev) {
    char head[48];
    int n = snprintf(head, sizeof head, "p=%d c=%u l=%d;", posted ? 1 : 0, counted, lines);
    h = stream_fnv(h, head, (size_t)n);
    if (!posted) return h;
    h = stream_fnv(h, ev->ns, strnlen(ev->ns, sizeof ev->ns));
    n = snprintf(head, sizeof head, ";k=%d;b=%d;t=%d;", (int)ev->kind, ev->b ? 1 : 0, (int)ev->type);
    h = stream_fnv(h, head, (size_t)n);
    if (std::isnan(ev->num)) h = stream_fnv(h, "nan", 3);
    else if (std::isinf(ev->num)) h = stream_fnv(h, ev->num < 0 ? "-inf" : "inf", ev->num < 0 ? 4 : 3);
    else { uint64_t bits; memcpy(&bits, &ev->num, 8); h = stream_fnv(h, &bits, 8); }
    h = stream_fnv(h, ";", 1);
    h = stream_fnv(h, ev->str, strnlen(ev->str, sizeof ev->str));
    h = stream_fnv(h, ";", 1);
    h = stream_fnv(h, ev->scope, strnlen(ev->scope, sizeof ev->scope));   /* the bytes behind the terminator are not text */
    return h;
}

struct StreamGen {
    StreamRng rng;
    size_t str_cap;
    bool clean = false;
    StreamGen(uint64_t seed, size_t cap) : rng(seed), str_cap(cap) {}
    size_t R(size_t n) { return rng.below(n); }
    static std::string rep(size_t n, char c) { return std::string(n, c); }
    std::string badbits(const std::string& body) {
        const size_t pick = R(14);
        if (clean) return body;
        switch (pick) {
            case 0: return body + "\\q";
            case 1: return body + "\\u0000";
            case 2: return body + "\\ud800";
            case 3: return body + "\\u00";
            case 4: return body + "\xff";
            case 5: return body + "\\";
            case 6: return body + "\\n";
            case 7: return body + "\\u00e9";
            case 8: return body + "\xc3\xa9";
            case 9: return body + "\\ud83d\\ude00";
            default: return body;
        }
    }
    /* a literal with a fault sometimes, closed unless R(k) says 0: two draws in a fixed order */
    std::string lit_bad(const std::string& body, size_t k) {
        const std::string t = badbits(body);
        const bool close = R(k) != 0;
        return lit(t, close);
    }
    std::string lit(const std::string& body, bool close = true) { return "\"" + body + ((close || clean) ? "\"" : ""); }
    std::string around(size_t room_bytes) {
        const size_t n = room_bytes - 2 + R(5);
        const std::string b = rep(n, "abcxyz/_-"[R(9)]);
        return lit_bad(b, 8);
    }
    std::string pick_src() {
        switch (R(9)) {
            case 0: return lit("cyd-01");
            case 1: return lit_bad("cyd-01", 6);
            case 2: return lit("other");
            case 3: return around(47);
            case 4: return lit(rep(30 + R(40), 's'));
            case 5: return "12";
            case 6: return lit_bad("x", 5);
            case 7: return lit(rep(31, 'i'));
            default: return lit("peer" + std::to_string(R(10)));
        }
    }
    std::string pick_type() {
        switch (R(11)) {
            case 0: case 1: case 2: return lit("state");
            case 3: return lit("heartbeat");
            case 4: return lit("event");
            case 5: return lit("bogus");
            case 6: return lit_bad(R(2) ? "state" : "heartbeat", 6);
            case 7: return around(23);
            case 8: return "null";
            case 9: return lit("ack");
            default: return lit("STATE");
        }
    }
    std::string pick_scope() {
        switch (R(7)) {
            case 0: return lit("global");
            case 1: return lit_bad("glo", 5);
            case 2: return around(11);
            case 3: return "5";
            case 4: return lit("");
            default: return lit("local");
        }
    }
    std::string pick_ns() {
        switch (R(10)) {
            case 0: case 1: return lit("x/y");
            case 2: return lit("_device/cyd-01/confirm");
            case 3: return lit_bad("n", 5);
            case 4: return around(95);
            case 5: return lit("");
            case 6: return "null";
            case 7: return "[\"a\"]";
            case 8: return lit(rep(90 + R(10), 'n'));
            default: return lit("a/b/c");
        }
    }
    std::string pick_val() {
        switch (R(26)) {
            case 0: return "7"; case 1: return "-3.5e2"; case 2: return "true"; case 3: return "false"; case 4: return "null";
            case 5: return "trueish"; case 6: return "falsey"; case 7: return "nul"; case 8: return "nullx";
            case 9: return lit("hello");
            case 10: return lit_bad("v", 5);
            case 11: return around(str_cap - 1);
            case 12: return "[1,2,3]";
            case 13: return "[1,[2,{\"a\":\"]\"}]]";
            case 14: return "[1,2";
            case 15: return "{\"a\":1";
            case 16: return "[\"" + rep(str_cap - 6 + R(10), 'q') + "\"]";
            case 17: return "1e400";
            case 18: return "0x1p3";
            case 19: return " 5";
            case 20: return "nan";
            case 21: return "inf";
            case 22: return "1.5abc";
            case 23: return "-";
            case 24: return "{\"type\":\"event\",\"src\":\"cyd-01\"}";
            default: return "\"\"";
        }
    }
    /* flags: 1 = a field may be missing, 2 = doubled, 4 = nested, 8 = another order */
    std::string base_message(int flags) {
        std::vector<std::string> f;
        const bool miss = (flags & 1) != 0;
        if (!miss || R(10) != 0) f.push_back("\"ns\":" + pick_ns());
        if (!miss || R(8) != 0) f.push_back("\"src\":" + pick_src());
        if (!miss || R(8) != 0) f.push_back("\"type\":" + pick_type());
        if (R(2)) f.push_back("\"scope\":" + pick_scope());
        if (!miss || R(12) != 0) f.push_back("\"val\":" + pick_val());
        if (R(6) == 0) f.push_back("\"seq\":" + std::to_string(R(1000)));
        if ((flags & 2) && !f.empty() && R(2) == 0) f.push_back(f[R(f.size())]);
        if (flags & 8) for (size_t i = f.size(); i > 1; i--) if (R(4) == 0) std::swap(f[i - 1], f[R(i)]);
        const char* sp = R(5) == 0 ? " " : "";
        std::string m = "{";
        for (size_t i = 0; i < f.size(); i++) { if (i) m += std::string(",") + sp; m += f[i]; }
        if ((flags & 4) && R(2) == 0) m += ",\"x\":{\"val\":5,\"src\":\"cyd-01\"}";
        return m + "}";
    }
    std::string pick_topic() {
        switch (R(9)) {
            case 0: case 1: case 2: return "composeio/global/x/y";
            case 3: return "x/y";
            case 4: return "composeio/loc/_device/cyd-01/confirm";
            case 5: return "composeio//x/y";
            case 6: return "composeio/" + rep(5 + R(14), 's') + "/a/b";
            case 7: return std::string("composeio/g\0l/x/y", 16);
            default: return "composeio/global/" + rep(R(130), 'n');
        }
    }
};

/*
 * Run the stream.  `sink` has: void begin(int cls); and
 *   void message(const std::string& topic, const std::string& payload, const char* own_id, const char* confirm, int64_t now_us);
 * which runs the message and adds its outcome (stream_outcome) to the hash of the current class.  The own id, the confirm
 * name and the time change from message to message as they do on a board.
 */
template <int STR, class Sink>
inline void stream_run(Sink& sink) {
    StreamGen g(20261226u, (size_t)STR);
    int64_t now = 1000000;
    const char* own = "cyd-01";
    char own31[32]; memset(own31, 'i', 31); own31[31] = 0;
    const char* confirm = "";
    auto feed = [&](const std::string& payload) {
        const std::string topic = g.pick_topic();
        switch (g.R(12)) { case 0: confirm = "_device/cyd-01/confirm"; break; case 1: confirm = "x/y"; break; case 2: case 3: confirm = ""; break; default: break; }
        const size_t pk = g.R(60);
        if (pk == 0) own = own31; else if (pk == 1) own = "cyd-display"; else if (pk == 2) own = "cyd-01";
        const size_t gap = g.R(3);
        now += gap == 0 ? 20 * 1000000LL : (g.R(2) ? 1000 : 9999999);
        sink.message(topic, payload, own, confirm, now);
    };
    for (int cls = 0; cls < kStreamClasses; cls++) {
        sink.begin(cls);
        if (cls == 0) {
            for (int i = 0; i < 3000; i++) { g.clean = true; const std::string m = g.base_message(0); g.clean = false; feed(m); }
        } else if (cls == 1) {
            for (int i = 0; i < 40; i++) {
                g.clean = true; const std::string m = g.base_message(0); g.clean = false;
                for (size_t len = 0; len <= m.size(); len++) feed(m.substr(0, len));
            }
        } else if (cls == 2) {
            for (int i = 0; i < 600; i++) {
                g.clean = g.R(2) != 0; const std::string m = g.base_message(0); g.clean = false;
                for (int k = 0; k < 6; k++) {
                    std::string c = m;
                    const size_t at = g.R(c.size());
                    const bool special = g.R(5) == 0;
                    const size_t which = g.R(7);
                    const size_t any = g.R(256);
                    c[at] = special ? "\"\\\xff{[,:"[which] : (char)any;
                    feed(c);
                }
            }
        } else if (cls == 3) {
            for (int i = 0; i < 3000; i++) { g.clean = g.R(2) != 0; const std::string m = g.base_message(1 | 2 | 4 | 8); g.clean = false; feed(m); }
        } else {
            for (int i = 0; i < 2500; i++) {
                g.clean = false;
                /* one statement for each field: the order of evaluation inside one expression is not fixed */
                std::string m = "{\"ns\":";
                m += g.R(2) ? g.around(95) : g.pick_ns();
                m += ",\"src\":";
                m += g.R(2) ? g.around(47) : g.pick_src();
                m += ",\"type\":";
                m += g.R(2) ? g.around(23) : g.pick_type();
                m += ",\"scope\":";
                m += g.R(2) ? g.around(11) : g.pick_scope();
                m += ",\"val\":";
                m += g.R(2) ? g.around(g.str_cap - 1) : g.pick_val();
                m += "}";
                feed(m);
            }
        }
    }
}

#endif /* BUS_MQTT_READ_STREAM_H */
