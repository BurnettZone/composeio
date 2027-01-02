/*
 * bus_route_selftest.cpp -- where a bus event goes (env native_bus_route).
 *
 * bus_route.h is the one place that says what a drain or a transport does with a null, an unknown and a value; the
 * chip code calls it.  Here: the whole table (every stage, every kind, unknown or not), the rules that hold across it
 * (a null never meets a control consumer, freshness counts a null, an unknown is never a value), the empty value of a
 * state message against every other message type, and the sender's refusal (what is sent, what is counted, what is said).
 *
 *   pio run -e native_bus_route && .pio/build/native_bus_route/program      Exit 0 = every check passed.
 */
#include "bus_route.h"

#include <cstdio>
#include <cstring>
#include <string>
#include <cstdint>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

typedef BusEvent::Kind K;

static const char* fresh_name(BusFresh f) { return f == BusFresh::Nothing ? "nothing" : f == BusFresh::Unknown ? "unknown" : "arrival"; }
static const char* dest_name(BusDest d) { return d == BusDest::Stop ? "stop" : d == BusDest::SceneNull ? "scene-null" : "sieve"; }

struct Row { BusStage stage; bool unknown; K kind; BusFresh fresh; BusDest dest; };

int main() {
    /* the table, written out: 4 stages x unknown or not x 4 kinds */
    const BusStage R = BusStage::Receive, B = BusStage::BootDrain, S = BusStage::SceneDrain, G = BusStage::GaugeDrain;
    const BusFresh fN = BusFresh::Nothing, fU = BusFresh::Unknown, fA = BusFresh::Arrival;
    const BusDest dX = BusDest::Stop, dZ = BusDest::SceneNull, dV = BusDest::Sieve;
    const Row table[] = {
        /* Receive: tells freshness nothing; a null skips the intercepts, anything else is intercepted, unknown or not */
        {R, false, K::Number, fN, dV}, {R, false, K::Bool, fN, dV}, {R, false, K::String, fN, dV}, {R, false, K::Null, fN, dZ},
        {R, true,  K::Number, fN, dV}, {R, true,  K::Bool, fN, dV}, {R, true,  K::String, fN, dV}, {R, true,  K::Null, fN, dZ},
        /* BootDrain: no freshness, no scene: a null is finished, the rest meets the control consumers */
        {B, false, K::Number, fN, dV}, {B, false, K::Bool, fN, dV}, {B, false, K::String, fN, dV}, {B, false, K::Null, fN, dX},
        {B, true,  K::Number, fN, dV}, {B, true,  K::Bool, fN, dV}, {B, true,  K::String, fN, dV}, {B, true,  K::Null, fN, dX},
        /* SceneDrain: freshness first; an unknown is told and stops; a null goes to the scene alone */
        {S, false, K::Number, fA, dV}, {S, false, K::Bool, fA, dV}, {S, false, K::String, fA, dV}, {S, false, K::Null, fA, dZ},
        {S, true,  K::Number, fU, dX}, {S, true,  K::Bool, fU, dX}, {S, true,  K::String, fU, dX}, {S, true,  K::Null, fU, dX},
        /* GaugeDrain: as the scene drain, but a null moves no needle */
        {G, false, K::Number, fA, dV}, {G, false, K::Bool, fA, dV}, {G, false, K::String, fA, dV}, {G, false, K::Null, fA, dX},
        {G, true,  K::Number, fU, dX}, {G, true,  K::Bool, fU, dX}, {G, true,  K::String, fU, dX}, {G, true,  K::Null, fU, dX},
    };
    CHECK(sizeof(table) / sizeof(table[0]) == 32);
    for (const Row& r : table) {
        const BusRoute got = bus_route(r.stage, r.unknown, r.kind);
        const bool ok = got.fresh == r.fresh && got.dest == r.dest;
        if (!ok) printf("  stage %d unknown %d kind %d: got %s/%s, want %s/%s\n", (int)r.stage, r.unknown, (int)r.kind,
                        fresh_name(got.fresh), dest_name(got.dest), fresh_name(r.fresh), dest_name(r.dest));
        CHECK(ok);
    }

    /* rules that hold across the table, stated again so that a change of the table cannot weaken them unseen */
    const BusStage stages[] = {R, B, S, G};
    for (BusStage st : stages) {
        for (bool unknown : {false, true}) {
            /* (1) a null never meets a control consumer: it is never sent to the sieve */
            CHECK(bus_route(st, unknown, K::Null).dest != BusDest::Sieve);
            /* a value that is not an unknown is never taken for a null, and always reaches the control consumers first
             * (or, at Receive, the intercepts) */
            for (K k : {K::Number, K::Bool, K::String}) {
                const BusRoute r = bus_route(st, false, k);
                CHECK(r.dest == BusDest::Sieve);
            }
        }
        /* an unknown is never a value for anyone: where freshness is told, it stops */
        if (st == S || st == G) for (K k : {K::Number, K::Bool, K::String, K::Null}) {
            const BusRoute r = bus_route(st, true, k);
            CHECK(r.fresh == BusFresh::Unknown && r.dest == BusDest::Stop);
        }
    }
    /* (3) freshness counts a null as a word from its publisher, where freshness is told at all */
    CHECK(bus_route(S, false, K::Null).fresh == BusFresh::Arrival);
    CHECK(bus_route(G, false, K::Null).fresh == BusFresh::Arrival);
    /* (2) only the scene drain hands a null to the scene; a transport's receive path queues it, skipping the intercepts */
    CHECK(bus_route(S, false, K::Null).dest == BusDest::SceneNull);
    CHECK(bus_route(R, false, K::Null).dest == BusDest::SceneNull);
    CHECK(bus_route(G, false, K::Null).dest == BusDest::Stop && bus_route(B, false, K::Null).dest == BusDest::Stop);

    /* (4) the empty value: a null on a state message, nothing on any other type */
    {
        const BusMessageType all[] = {BusMessageType::State, BusMessageType::Event, BusMessageType::ConfigPush,
                                      BusMessageType::ConfigRequest, BusMessageType::Heartbeat, BusMessageType::Discovery,
                                      BusMessageType::TimeSync, BusMessageType::Binding, BusMessageType::Ack,
                                      BusMessageType::LogEntry};
        int nulls = 0;
        for (BusMessageType t : all) nulls += bus_empty_is_null(t) ? 1 : 0;
        CHECK(bus_empty_is_null(BusMessageType::State) && nulls == 1);
        CHECK(!bus_empty_is_null(BusMessageType::Heartbeat) && !bus_empty_is_null(BusMessageType::Ack));
        /* the wire side of it: no bytes decode to None; one byte 0 is the number 0 (the empty text), and is no null */
        double num = 5; char str[16] = "keep";
        CHECK(bus_value_decode(nullptr, 0, &num, str, sizeof str) == BusValueKind::None);
        const uint8_t zero[1] = {0};
        CHECK(bus_value_decode(zero, 1, &num, str, sizeof str) == BusValueKind::Number && num == 0);
    }

    /* (5) the sender: what fits is sent whole; what does not is counted, said by the rule, and nothing is written */
    {
        BusTextRefusals r; uint8_t out[8]; size_t n = 99; bool say = true;
        memset(out, 0xAA, sizeof out);
        CHECK(bus_send_text(r, 1000, "abcdefg", out, sizeof out, &n, &say) && n == 8 && out[0] == 7 && !memcmp(out + 1, "abcdefg", 7) && !say && r.total == 0);
        memset(out, 0xAA, sizeof out);
        CHECK(!bus_send_text(r, 1000, "abcdefgh", out, sizeof out, &n, &say) && n == 0 && say && r.total == 1);
        bool untouched = true;
        for (uint8_t b : out) untouched = untouched && b == 0xAA;
        CHECK(untouched);                                             /* nothing was cut and sent */
        CHECK(!bus_send_text(r, 2000, "abcdefgh", out, sizeof out, &n, &say) && !say && r.total == 2);      /* inside 10 s: counted */
        CHECK(!bus_send_text(r, 1000 + kBusRefusalLogIntervalUs, "twelve chars", out, sizeof out, &n, &say) && say && r.total == 3);
        CHECK(bus_send_text(r, 5, "", out, sizeof out, &n, &say) && n == 1 && out[0] == 0 && r.total == 3);      /* the empty text is one byte, no refusal */
        CHECK(bus_send_text(r, 5, "ok", out, sizeof out, nullptr, nullptr) && r.total == 3);
    }
    {   /* a UART frame: 200 bytes whole, 201 refused, and the count is the same as the encoder's own refusal */
        uint8_t out[1 + kBusFrameMaxString]; size_t n = 0; bool say = false;
        BusTextRefusals r;
        std::string a(kBusFrameMaxString, 'a'), b(kBusFrameMaxString + 1, 'a');
        CHECK(bus_send_text(r, 1, a.c_str(), out, sizeof out, &n, &say) && n == 1 + kBusFrameMaxString && r.total == 0);
        CHECK(!bus_send_text(r, 1, b.c_str(), out, sizeof out, &n, &say) && say && r.total == 1);
    }

    printf("native_bus_route: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
