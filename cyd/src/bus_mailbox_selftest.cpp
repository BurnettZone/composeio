/*
 * bus_mailbox_selftest.cpp — host harness for the per-namespace coalescing
 * mailbox (bus_mailbox.h) that replaced the 16-deep inbound FIFO on both the
 * MQTT and UART receive paths.  [SPEC:CXC-EMBED-REACTIVE] DP-CIO-6.
 *
 *   pio run -e native_mailbox && .pio/build/native_mailbox/program
 * Must print "ALL PASS" and exit 0.
 *
 * ⛔ WHAT THIS PROVES, and what it deliberately cannot.  It exercises the
 * MAILBOX LOGIC directly — coalescing, the retained-flood survival that was
 * the whole point, and the drop counter's boundary — and it hammers post()
 * against poll() from two real threads under the SAME std::mutex discipline
 * the firmware uses, checking every drained event is internally consistent
 * (no torn slot).  It does NOT run FreeRTOS: the on-target sync is a
 * priority-inheriting FreeRTOS mutex, and this host proxy proves the LOGIC is
 * corruption-free when the critical section is honoured, not that the target
 * mutex is wired correctly (that is a code-review fact, checked by reading
 * mailbox_post / poll in bus_mqtt.cpp and bus_uart.cpp).
 *
 * ⛔ EVERY RULE IS ASSERTED IN BOTH DIRECTIONS where an instrument that can
 * only report success would otherwise pass.  The drop counter is checked to
 * STAY ZERO below capacity AND to move above it; coalescing is checked to
 * collapse duplicates AND to preserve distinct namespaces.
 */

#ifdef MAILBOX_CORPUS_TEST

#include "bus_mailbox.h"
#include "bus_frame.h"
#include "bus_value_span.h"
#include "bus_text_refusal.h"

#include <atomic>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>
#include <cstdint>
#include <cstdlib>

static int s_pass = 0, s_fail = 0;

#define CHECK(cond, ...)                                                  \
    do {                                                                  \
        if (cond) { s_pass++; }                                           \
        else { s_fail++; printf("FAIL: "); printf(__VA_ARGS__);           \
               printf("\n"); }                                            \
    } while (0)

/* Build an event whose fields are a deterministic function of a key, so a
 * drained event can be checked for INTERNAL CONSISTENCY (ns, num and str must
 * all agree) — the tell of a torn slot. */
static BusEvent mk(int key, double value) {
    BusEvent ev = {};
    snprintf(ev.ns, sizeof(ev.ns), "n%04d", key);
    ev.kind = BusEvent::Kind::Number;
    ev.num = value;
    snprintf(ev.str, sizeof(ev.str), "n%04d", key);   /* mirrors ns */
    ev.type = BusMessageType::State;
    return ev;
}

/* ------------------------------------------------------------------ */
/* (a) two updates to the SAME namespace coalesce to the LATEST         */
/* ------------------------------------------------------------------ */
static void test_coalesce() {
    BusMailbox<8> m;
    CHECK(m.post(mk(1, 10.0)), "coalesce: first post stored");
    CHECK(m.post(mk(1, 20.0)), "coalesce: second post stored");
    CHECK(m.post(mk(1, 30.0)), "coalesce: third post stored");
    /* Three posts to one ns must leave exactly ONE pending slot... */
    CHECK(m.pending() == 1, "coalesce: 3 same-ns posts -> 1 pending (got %zu)",
          m.pending());
    BusEvent out = {};
    CHECK(m.poll(&out), "coalesce: one slot drains");
    /* ...carrying the LATEST value, not the first or a blend. */
    CHECK(out.num == 30.0, "coalesce: latest value wins (got %g)", out.num);
    CHECK(!m.poll(&out), "coalesce: nothing more pending");
    CHECK(m.dropped() == 0, "coalesce: no drops (got %u)", m.dropped());
}

/* ------------------------------------------------------------------ */
/* (b) the RETAINED FLOOD: N distinct namespaces, N far past the old    */
/*     16-deep FIFO, all arriving before a single drain — all survive.  */
/* ------------------------------------------------------------------ */
static void test_retained_flood() {
    /* CAP mirrors the MQTT transport (kMaxSubs 16 + kMaxPersist 4 + 4). */
    static BusMailbox<24> m;
    const int N = 24;                 /* full width — every subscribed ns */
    for (int i = 0; i < N; i++)
        CHECK(m.post(mk(i, i * 1.5)), "flood: ns %d stored", i);
    CHECK(m.pending() == (size_t)N, "flood: all %d survive the burst "
          "(got %zu) — this is the bug the FIFO had", N, m.pending());
    CHECK(m.dropped() == 0, "flood: nothing dropped at capacity (got %u)",
          m.dropped());
    /* Drain and confirm EVERY namespace came back exactly once with its own
     * value — no slot aliased another. */
    bool seen[24] = {};
    BusEvent out = {};
    int drained = 0;
    while (m.poll(&out)) {
        int k = atoi(out.ns + 1);
        CHECK(k >= 0 && k < N && !seen[k], "flood: %s drained once", out.ns);
        CHECK(out.num == k * 1.5, "flood: %s value intact (got %g)", out.ns,
              out.num);
        CHECK(strcmp(out.ns, out.str) == 0, "flood: %s slot not torn", out.ns);
        seen[k] = true;
        drained++;
    }
    CHECK(drained == N, "flood: drained all %d (got %d)", N, drained);
}

/* ------------------------------------------------------------------ */
/* (c) the drop counter moves ONLY on genuine structure-full, and it    */
/*     stays put right up to the boundary (both directions).            */
/* ------------------------------------------------------------------ */
static void test_drop_boundary() {
    BusMailbox<4> m;
    /* Fill every slot with a DISTINCT namespace — no coalescing possible. */
    for (int i = 0; i < 4; i++) CHECK(m.post(mk(i, i)), "boundary: fill %d", i);
    CHECK(m.dropped() == 0, "boundary: full but no drop yet (got %u)",
          m.dropped());
    /* A fifth DISTINCT namespace has nowhere to go — a genuine overflow. */
    CHECK(!m.post(mk(99, 99)), "boundary: 5th distinct ns refused");
    CHECK(m.dropped() == 1, "boundary: exactly one drop (got %u)", m.dropped());
    /* But a repeat of an ALREADY-pending ns still coalesces — a full mailbox
     * is not a wall to updates it can absorb. */
    CHECK(m.post(mk(0, 123)), "boundary: coalesce into full mailbox");
    CHECK(m.dropped() == 1, "boundary: coalesce did not count as a drop "
          "(got %u)", m.dropped());
    /* Drain one, and the freed slot lets a new ns in again — no drop. */
    BusEvent out = {};
    CHECK(m.poll(&out), "boundary: drain one");
    CHECK(m.post(mk(50, 50)), "boundary: freed slot accepts a new ns");
    CHECK(m.dropped() == 1, "boundary: still one drop total (got %u)",
          m.dropped());
}

/* ------------------------------------------------------------------ */
/* (d) CROSS-TASK: a writer and a reader on separate threads, under the  */
/*     mutex discipline the transport uses, never produce a torn slot.   */
/* ------------------------------------------------------------------ */
static void test_concurrent() {
    static BusMailbox<32> m;   /* >= distinct-ns so no drops expected */
    std::mutex lock;
    std::atomic<bool> done{false};
    std::atomic<long> torn{0}, drained{0};
    const int kDistinct = 32;
    const long kWrites = 400000;

    std::thread writer([&] {
        for (long i = 0; i < kWrites; i++) {
            int key = (int)(i % kDistinct);
            BusEvent ev = mk(key, (double)key);   /* value == key, always */
            std::lock_guard<std::mutex> g(lock);
            m.post(ev);
        }
        done = true;
    });

    auto reap = [&](const BusEvent& out) {
        /* The slot must be internally consistent: if ns says key K then num
         * must be K and str must match ns.  Anything else is a torn read. */
        int k = atoi(out.ns + 1);
        if (out.num != (double)k || strcmp(out.ns, out.str) != 0) torn++;
        drained++;
    };

    std::thread reader([&] {
        BusEvent out = {};
        while (!done.load()) {
            std::lock_guard<std::mutex> g(lock);
            while (m.poll(&out)) reap(out);
        }
        /* final sweep */
        std::lock_guard<std::mutex> g(lock);
        while (m.poll(&out)) reap(out);
    });

    writer.join();
    reader.join();

    CHECK(torn.load() == 0, "concurrent: no torn slots across %ld writes "
          "(saw %ld)", kWrites, torn.load());
    CHECK(drained.load() > 0, "concurrent: reader actually drained events "
          "(%ld) — the test is not vacuous", drained.load());
    CHECK(m.dropped() == 0, "concurrent: no drops with CAP >= distinct ns "
          "(got %u)", m.dropped());
    CHECK(m.pending() == 0, "concurrent: mailbox empty at end (got %zu)",
          m.pending());
}

/* ------------------------------------------------------------------ */
/* (f) the two-tier mailbox: regular slots for small text, big slots for the one large state */
/* ------------------------------------------------------------------ */
typedef BusMailbox<4, 32, 2, 200> TwoTier;
static BusEventT<200> tt_ev(const char* ns, size_t len, char fill = 'v') {
    BusEventT<200> e = {};
    snprintf(e.ns, sizeof e.ns, "%s", ns);
    e.kind = BusEvent::Kind::String;
    memset(e.str, fill, len);
    e.str[len] = '\0';
    e.type = BusMessageType::State;
    return e;
}
static void test_two_tier() {
    CHECK(TwoTier::capacity() == 4 && TwoTier::big_capacity() == 2, "capacities");
    {   /* small goes regular, large goes big, both come back whole */
        TwoTier m;
        CHECK(m.post(tt_ev("a", 10)) && m.post(tt_ev("big", 150)) && m.pending() == 2, "stored");
        BusEventT<200> o = {};
        int small = 0, large = 0;
        while (m.poll(&o)) { if (strlen(o.str) == 10) ++small; if (strlen(o.str) == 150) ++large; }
        CHECK(small == 1 && large == 1 && m.pending() == 0 && m.dropped() == 0, "both back");
    }
    {   /* a large value takes a big slot only: with both taken the third is a counted drop, regular slots stay free */
        TwoTier m;
        CHECK(m.post(tt_ev("b1", 100)) && m.post(tt_ev("b2", 100)), "two big");
        CHECK(!m.post(tt_ev("b3", 100)) && m.dropped() == 1, "third large: dropped, counted");
        CHECK(m.post(tt_ev("s1", 5)) && m.post(tt_ev("s2", 5)) && m.post(tt_ev("s3", 5)) && m.post(tt_ev("s4", 5)), "regular still free");
        CHECK(!m.post(tt_ev("s5", 5)) && m.dropped() == 2, "everything full");
        BusEventT<200> o = {};
        int n = 0;
        while (m.poll(&o)) ++n;
        CHECK(n == 6 && m.pending() == 0, "six drained: %d", n);
    }
    {   /* a small value uses a free big slot when the regular ones are taken */
        TwoTier m;
        for (int i = 0; i < 4; ++i) { char ns[8]; snprintf(ns, sizeof ns, "r%d", i); CHECK(m.post(tt_ev(ns, 3)), "fill regular"); }
        CHECK(m.post(tt_ev("extra", 3)) && m.dropped() == 0 && m.pending() == 5, "into a big slot");
    }
    {   /* coalescing holds across both kinds: a name is in one slot; the newest value wins whatever its size */
        TwoTier m;
        CHECK(m.post(tt_ev("x", 5, '1')) && m.post(tt_ev("x", 150, '2')) && m.pending() == 1, "small then large: moved, one slot");
        CHECK(m.post(tt_ev("x", 7, '3')) && m.pending() == 1, "large then small: still one");
        BusEventT<200> o = {};
        CHECK(m.poll(&o) && strlen(o.str) == 7 && o.str[0] == '3' && !m.poll(&o), "the newest");
        /* the value grew while both big slots are held by others: the old value stays, the new one is a counted drop */
        CHECK(m.post(tt_ev("y", 5, 'a')) && m.post(tt_ev("p", 100)) && m.post(tt_ev("q", 100)), "setup");
        CHECK(!m.post(tt_ev("y", 100, 'b')) && m.dropped() == 1, "no big slot for the grown value");
        int seen_y = 0;
        while (m.poll(&o)) if (!strcmp(o.ns, "y")) { ++seen_y; CHECK(strlen(o.str) == 5 && o.str[0] == 'a', "old value kept"); }
        CHECK(seen_y == 1, "y once");
    }
    {   /* the slots of one kind never hold the other's text over the cap */
        TwoTier m;
        m.post(tt_ev("k", 31));                              /* 31 < 32: regular */
        m.post(tt_ev("l", 32));                              /* 32: needs a big slot */
        BusEventT<200> o = {};
        int l32 = 0, k31 = 0;
        while (m.poll(&o)) { if (strlen(o.str) == 32) ++l32; if (strlen(o.str) == 31) ++k31; }
        CHECK(l32 == 1 && k31 == 1, "edge of the regular size");
    }
}

/* ------------------------------------------------------------------ */
/* (g) the span of a structured value (what bus_mqtt.cpp delivers)      */
/* ------------------------------------------------------------------ */
static void test_span() {
    size_t n = 0;
    CHECK(bus_structured_span("{\"a\":1} rest", 100, &n) == BusSpan::Ok && n == 7, "balanced, stops at the end");
    { const char* t = "[1,[2,3],{\"b\":[]}]"; CHECK(bus_structured_span(t, 100, &n) == BusSpan::Ok && n == strlen(t), "nested"); }
    { const char* t = "{\"s\":\"}\"}"; CHECK(bus_structured_span(t, 100, &n) == BusSpan::Ok && n == strlen(t), "a bracket in a string does not count"); }
    { const char* t = "{\"s\":\"\\\"}\"}"; CHECK(bus_structured_span(t, 100, &n) == BusSpan::Ok && n == strlen(t), "an escaped quote does not end the string"); }
    CHECK(bus_structured_span("{\"a\":1}", 8, &n) == BusSpan::Ok && n == 7, "exactly cap-1 fits");
    CHECK(bus_structured_span("{\"a\":1}", 7, &n) == BusSpan::Oversize && n == 7, "cap bytes do not fit with the terminator");
    CHECK(bus_structured_span("{\"a\":[1,2", 100, &n) == BusSpan::Unbalanced, "never ends: not a state");
    CHECK(bus_structured_span("{\"a\":\"x]}", 100, &n) == BusSpan::Unbalanced, "a bracket inside an open string never closes the value");
    std::string big = "{\"k\":\"" + std::string(2000, 'z') + "\"}";
    CHECK(bus_structured_span(big.c_str(), 1026, &n) == BusSpan::Oversize && n == big.size(), "large balanced");
    /* the limit of a larger MQTT size (1026: up to 1025 bytes of value and the terminator), one under, at, one over */
    for (size_t len : {(size_t)1024, (size_t)1025, (size_t)1026, (size_t)1027}) {
        std::string v = "{\"k\":\"" + std::string(len - 8, 'z') + "\"}";
        const BusSpan sp = bus_structured_span(v.c_str(), 1026, &n);
        CHECK(v.size() == len && n == len && sp == (len <= 1025 ? BusSpan::Ok : BusSpan::Oversize), "span of %zu at cap 1026", len);
    }
}

/* ------------------------------------------------------------------ */
/* (e) the text cap is a setting PER TRANSPORT */
/* ------------------------------------------------------------------ */
/* Built twice (platformio.ini): native_mailbox with no setting (every cap the default, as before) and
 * native_mailbox_profile with MQTT set to 1026 bytes of text in two big slots (UART and CAN as before). */
static void test_per_transport_caps() {
    constexpr int kSlots = 32;                           /* kMaxSubs + kMaxPersist + 4 in bus_mqtt.cpp / bus_uart.cpp */
    typedef BusMailbox<kSlots, BUS_MAILBOX_STR_MQTT, BUS_MAILBOX_BIG_SLOTS_MQTT, BUS_EVENT_STR_CAP_MQTT> MqttBox;
    typedef BusMailbox<kSlots, BUS_MAILBOX_STR_UART, BUS_MAILBOX_BIG_SLOTS_UART, BUS_EVENT_STR_CAP_UART> UartBox;
    const size_t mqtt_b = MqttBox::storage_bytes(), uart_b = UartBox::storage_bytes();
    printf("  caps: mqtt %d (regular slots %d, big slots %d)  uart %d  can %d  consumer %d bytes of text; event %zu / %zu / %zu bytes\n",
           BUS_EVENT_STR_CAP_MQTT, BUS_MAILBOX_STR_MQTT, BUS_MAILBOX_BIG_SLOTS_MQTT, BUS_EVENT_STR_CAP_UART, BUS_EVENT_STR_CAP_CAN, BUS_EVENT_STR_CAP,
           sizeof(BusEventT<BUS_EVENT_STR_CAP_MQTT>), sizeof(BusEventT<BUS_EVENT_STR_CAP_UART>), sizeof(BusEventT<BUS_EVENT_STR_CAP_CAN>));
    printf("  static RAM of the two mailboxes (%d slots each): mqtt %zu  uart %zu bytes\n", kSlots, mqtt_b, uart_b);
#ifdef MAILBOX_PROFILE_TEST
    /* the profile build: MQTT takes a 1024-byte state in two big slots, UART and CAN as before */
    CHECK(BUS_EVENT_STR_CAP_MQTT == 1026 && BUS_MAILBOX_BIG_SLOTS_MQTT == 2 && BUS_MAILBOX_STR_MQTT == 96, "profile mqtt");
    CHECK(BUS_EVENT_STR_CAP_UART == 96 && BUS_EVENT_STR_CAP_CAN == 96 && BUS_MAILBOX_BIG_SLOTS_UART == 0 && BUS_MAILBOX_STR_UART == 96, "profile uart, can");
    CHECK(BUS_EVENT_STR_CAP == 1026, "the consumer's event holds the largest");
    CHECK(uart_b < (size_t)kSlots * 250, "the uart mailbox did not grow: %zu", uart_b);
    CHECK(mqtt_b - uart_b >= 2 * sizeof(BusEventT<1026>) && mqtt_b - uart_b <= 2 * sizeof(BusEventT<1026>) + 16, "mqtt costs two big slots: %zu", mqtt_b - uart_b);
    CHECK(mqtt_b < (size_t)kSlots * sizeof(BusEventT<1026>) / 3, "far below every slot being big: %zu", mqtt_b);
#else
    /* no setting: every cap is what it was before (96 here, 1024 on the Qualia tier) and all are equal */
#ifdef QUALIA_DISPLAY
    CHECK(BUS_EVENT_STR_CAP == 1024, "qualia default");
#else
    CHECK(BUS_EVENT_STR_CAP == 96, "default as before");
#endif
    CHECK(BUS_EVENT_STR_CAP_MQTT == BUS_EVENT_STR_CAP && BUS_EVENT_STR_CAP_UART == BUS_EVENT_STR_CAP && BUS_EVENT_STR_CAP_CAN == BUS_EVENT_STR_CAP, "all equal");
    CHECK(BUS_MAILBOX_BIG_SLOTS_MQTT == 0 && BUS_MAILBOX_BIG_SLOTS_UART == 0, "no big slots by default");
    CHECK(mqtt_b == uart_b, "same size");
    CHECK(sizeof(BusEvent) == sizeof(BusEventT<BUS_EVENT_STR_CAP_UART>), "BusEvent is what it was");
#endif
    /* a 1024-byte state passes the MQTT-sized box whole (when the cap allows it) and arrives in the consumer's event intact */
    if (BUS_EVENT_STR_CAP_MQTT >= 1026) {
        MqttBox box;
        BusEventT<BUS_EVENT_STR_CAP_MQTT> ev = {};
        snprintf(ev.ns, sizeof ev.ns, "example/structured/state");
        ev.kind = BusEvent::Kind::String;
        for (size_t len : {(size_t)391, (size_t)1024, (size_t)1025}) {
            std::string text(len, 'x');
            text[0] = '{'; text[len - 1] = '}';
            memcpy(ev.str, text.data(), len);
            ev.str[len] = '\0';
            ev.type = BusMessageType::State;
            CHECK(box.post(ev), "post %zu", len);
            BusEvent out = {};
            CHECK(box.poll(&out) && !strcmp(out.ns, ev.ns) && strlen(out.str) == len && !strcmp(out.str, text.c_str()) && out.kind == BusEvent::Kind::String, "intact %zu", len);
        }
    }
    /* a copy into a smaller text cap cuts at the terminator, never past it */
    {
        BusEventT<400> big = {};
        snprintf(big.ns, sizeof big.ns, "n");
        memset(big.str, 'z', 399); big.str[399] = '\0';
        BusEventT<16> small = {};
        memset(small.str, 'Q', sizeof small.str);
        bus_event_copy(&small, big);
        CHECK(strlen(small.str) == 15 && small.str[15] == '\0', "cut to the receiver's cap, terminated");
        BusEventT<16> tiny = {};
        BusEventT<400> back = {};
        snprintf(tiny.str, sizeof tiny.str, "hello");
        bus_event_copy(&back, tiny);
        CHECK(!strcmp(back.str, "hello"), "small into big");
    }
    /* the fields other than the text survive the copy */
    {
        BusEventT<400> a = {};
        snprintf(a.ns, sizeof a.ns, "some/ns"); a.kind = BusEvent::Kind::Bool; a.b = true; a.num = 2.5;
        a.type = BusMessageType::State; snprintf(a.scope, sizeof a.scope, "local"); a.unknown = true;
        BusEventT<96> c = {};
        bus_event_copy(&c, a);
        CHECK(!strcmp(c.ns, "some/ns") && c.kind == BusEvent::Kind::Bool && c.b && c.num == 2.5 && !strcmp(c.scope, "local") && c.unknown && c.type == BusMessageType::State, "fields");
    }
}


/* a mailbox with no large slots is the plain one: the same bytes as before the large slots existed */
struct PlainLayout { BusEventT<96> slot[32]; bool pending[32]; int pending_count; uint32_t dropped; };
static void test_plain_layout() {
    CHECK(sizeof(BusMailbox<32, 96>) == sizeof(PlainLayout), "no large slots: no extra bytes (%zu vs %zu)", sizeof(BusMailbox<32, 96>), sizeof(PlainLayout));
    CHECK(sizeof(BusEventT<96>) == sizeof(BusEvent) || BUS_EVENT_STR_CAP != 96, "a 96-byte event is the one it was");
}

/* ------------------------------------------------------------------ */
/* (h) the limit of each transport: one byte under, at, over; a multi-byte character over the edge */
/* ------------------------------------------------------------------ */
/* The text a framed transport (UART, CAN) delivers comes from bus_value_decode(): it stores at most cap-1 bytes and a
 * terminator.  A string longer than that is REFUSED (Oversize), never cut: nothing is written to the buffer, so a
 * half text cannot reach a label, and no character is split.  The length byte of the wire form is one byte: no
 * string is longer than 255. */
static size_t decode_text(size_t len, size_t cap, std::string* out, BusValueKind* kind, bool utf8_straddle = false,
                          bool* untouched = nullptr) {
    std::vector<uint8_t> v(len + 1, 'a');
    v[0] = (uint8_t)len;
    if (utf8_straddle && len >= 3) {            /* put a 3-byte character (U+20AC) so that it straddles byte cap-1 */
        const size_t at = cap - 3;              /* text bytes cap-3, cap-2, cap-1: the edge falls inside it */
        v[1 + at] = 0xE2; v[2 + at] = 0x82; v[3 + at] = 0xAC;
    }
    std::vector<char> buf(cap + 8, 'Q');
    double num = 0;
    *kind = bus_value_decode(v.data(), v.size(), &num, buf.data(), cap);
    if (untouched) *untouched = (std::string(buf.data(), buf.size()) == std::string(buf.size(), 'Q'));
    *out = (*kind == BusValueKind::String) ? std::string(buf.data()) : std::string();
    return (*kind == BusValueKind::String) ? strlen(buf.data()) : 0;
}
static void test_framed_limits() {
    BusValueKind k;
    std::string t;
    bool untouched = false;
    for (size_t cap : {(size_t)BUS_EVENT_STR_CAP_UART, (size_t)BUS_EVENT_STR_CAP_CAN, (size_t)32}) {
        /* one byte under, at, and over the room (cap-1 text bytes) */
        CHECK(decode_text(cap - 2, cap, &t, &k) == cap - 2 && k == BusValueKind::String, "cap %zu: one under fits whole", cap);
        CHECK(decode_text(cap - 1, cap, &t, &k) == cap - 1 && k == BusValueKind::String, "cap %zu: at the limit fits whole", cap);
        CHECK(t == std::string(cap - 1, 'a'), "cap %zu: the text at the limit is whole", cap);
        if (cap + 1 <= 255) {
            decode_text(cap, cap, &t, &k, false, &untouched);
            CHECK(k == BusValueKind::Oversize, "cap %zu: one over is refused", cap);
            CHECK(untouched, "cap %zu: a refused text writes nothing", cap);
            decode_text(cap + 50 <= 255 ? cap + 50 : 255, cap, &t, &k, false, &untouched);
            CHECK(k == BusValueKind::Oversize && untouched, "cap %zu: far over is refused too", cap);
        }
        /* a multi-byte character over the edge: refused whole, the buffer is not written, no half character */
        if (cap >= 8 && cap + 1 <= 255) {
            decode_text(cap + 1, cap, &t, &k, true, &untouched);
            CHECK(k == BusValueKind::Oversize && untouched, "cap %zu: a character over the edge: refused, nothing written", cap);
            /* and the same character wholly inside the room is kept whole */
            const size_t at = cap - 4;
            std::vector<uint8_t> v(cap, 'a'); v[0] = (uint8_t)(cap - 1);
            v[1 + at] = 0xE2; v[2 + at] = 0x82; v[3 + at] = 0xAC;
            std::vector<char> buf(cap, 'Q'); double num;
            CHECK(bus_value_decode(v.data(), v.size(), &num, buf.data(), cap) == BusValueKind::String
                  && (uint8_t)buf[at] == 0xE2 && (uint8_t)buf[at + 2] == 0xAC && strlen(buf.data()) == cap - 1,
                  "cap %zu: a character inside the room is whole", cap);
        }
        /* a short text after a long one: the long one left nothing behind */
        {
            std::vector<uint8_t> big(cap + 1, 'b'); big[0] = (uint8_t)cap;
            const uint8_t small[4] = {3, 'o', 'k', '!'};
            std::vector<char> buf(cap, 'Q'); double num;
            CHECK(bus_value_decode(big.data(), big.size(), &num, buf.data(), cap) == BusValueKind::Oversize, "cap %zu: long one refused", cap);
            CHECK(bus_value_decode(small, 4, &num, buf.data(), cap) == BusValueKind::String && !strcmp(buf.data(), "ok!"),
                  "cap %zu: the short one after it is exactly itself", cap);
        }
    }
    /* a caller that gives no buffer does not ask for the text: nothing to refuse */
    {
        std::vector<uint8_t> v(201, 'a'); v[0] = 200; double num;
        CHECK(bus_value_decode(v.data(), v.size(), &num, nullptr, 0) == BusValueKind::String, "no buffer: the string is still a string");
        char one[1];
        CHECK(bus_value_decode(v.data(), v.size(), &num, one, 0) == BusValueKind::String, "no room given: still a string");
    }
    /* a string that is not valid UTF-8 stays Raw, long or not (the refusal comes after the shape is known) */
    {
        std::vector<uint8_t> v(201, 'a'); v[0] = 200; v[5] = 0xFF; char buf[96]; double num;
        CHECK(bus_value_decode(v.data(), v.size(), &num, buf, sizeof buf) == BusValueKind::Raw, "a long invalid string is Raw, not Oversize");
    }
    /* the wire form cannot carry more than 255 text bytes, whatever the cap */
    {
        std::vector<uint8_t> v(257, 'a'); v[0] = 255;       /* length byte says 255, 256 bytes follow: not a string */
        char buf[400]; double num;
        CHECK(bus_value_decode(v.data(), v.size(), &num, buf, sizeof buf) != BusValueKind::String, "a length byte that does not match is not a string");
        std::vector<uint8_t> w(256, 'a'); w[0] = 255;       /* 255 and 255 bytes follow: the largest string */
        CHECK(bus_value_decode(w.data(), w.size(), &num, buf, sizeof buf) == BusValueKind::String && strlen(buf) == 255, "255 bytes with a cap of 400: whole");
    }
    /* a classic CAN frame holds 8 data bytes: 7 text bytes, far under any cap */
    {
        const uint8_t f[8] = {7, 'a','b','c','d','e','f','g'};
        char buf[BUS_EVENT_STR_CAP_CAN]; double num;
        CHECK(bus_value_decode(f, 8, &num, buf, sizeof buf) == BusValueKind::String && !strcmp(buf, "abcdefg"), "a full CAN frame");
    }
}

/* (i) the MQTT string reader and the refusal count: the same edge, the same treatment */
static void test_text_refusal() {
    const size_t cap = BUS_EVENT_STR_CAP_MQTT;
    for (size_t len : {cap - 2, cap - 1, cap, cap + 1, cap + 40}) {
        std::string lit = "\"" + std::string(len, 'a') + "\"";
        std::vector<char> buf(cap + 8, 'Q');
        bool too_long = true;
        const bool ok = bus_json_string(lit.c_str(), buf.data(), cap, &too_long);
        if (len <= cap - 1) CHECK(ok && !too_long && strlen(buf.data()) == len, "mqtt string of %zu (cap %zu): taken whole", len, cap);
        else CHECK(!ok && too_long, "mqtt string of %zu (cap %zu): refused and said to be too long", len, cap);
    }
    {   /* a literal that never ends is not "too long": it is malformed */
        std::string lit = "\"" + std::string(cap - 3, 'a');
        std::vector<char> buf(cap, 'Q'); bool too_long = true;
        CHECK(!bus_json_string(lit.c_str(), buf.data(), cap, &too_long) && !too_long, "an unterminated string that fits is not too long");
    }
    {   /* a multi-byte character over the edge: refused too */
        std::string lit = "\"" + std::string(cap - 2, 'a') + "\xE2\x82\xAC\"";
        std::vector<char> buf(cap, 'Q'); bool too_long = false;
        CHECK(!bus_json_string(lit.c_str(), buf.data(), cap, &too_long) && too_long, "a character over the edge: refused");
    }
    {   /* an escaped quote is one byte of text, as the wire gets it */
        std::string lit = "\"" + std::string(cap - 2, 'a') + "\\\"\"";
        std::vector<char> buf(cap, 'Q'); bool too_long = true;
        CHECK(bus_json_string(lit.c_str(), buf.data(), cap, &too_long) && !too_long && strlen(buf.data()) == cap - 1, "an escaped quote counts as one byte");
    }
    {   /* the count: every refusal is counted; the line is for the first and then one in 10 s */
        BusTextRefusals r;
        CHECK(r.note(1000) && r.total == 1, "the first refusal is said");
        CHECK(!r.note(2000) && !r.note(9999999) && r.total == 3, "the next ones within 10 s are counted, not said");
        CHECK(r.note(1000 + kBusRefusalLogIntervalUs) && r.total == 4, "10 s after the line: said again, with the total");
        CHECK(!r.note(1000 + kBusRefusalLogIntervalUs + 5) && r.total == 5, "and quiet again");
        BusTextRefusals z;     /* a clock that starts at 0 must still say the first one */
        CHECK(z.note(0) && !z.note(5) && z.total == 2, "the first is said at time 0, the next is not");
    }
}

/* (j) a message too large to read, or one that arrives in parts: dropped, counted once, said by the same rule */
static void test_message_refusal() {
    const int cap = 512;           /* the payload buffer of a default build: 512 or more does not fit with its terminator */
    CHECK(bus_mqtt_size_route(0, 100, 100, cap) == BusMqttSize::Read, "a small message is read");
    CHECK(bus_mqtt_size_route(0, cap - 1, cap - 1, cap) == BusMqttSize::Read, "one byte under the buffer is read");
    CHECK(bus_mqtt_size_route(0, cap, cap, cap) == BusMqttSize::TooLarge, "a whole message of the buffer's size does not fit");
    CHECK(bus_mqtt_size_route(0, 549, 549, cap) == BusMqttSize::TooLarge, "a 549-byte message is too large");
    CHECK(bus_mqtt_size_route(0, 1024, 1128, cap) == BusMqttSize::FragmentFirst, "the first part of a message in parts");
    CHECK(bus_mqtt_size_route(1024, 104, 1128, cap) == BusMqttSize::FragmentRest, "a later part");
    {   /* a message in three parts is one refusal, and its line is the first one */
        BusTextRefusals r; bool say = false;
        CHECK(bus_mqtt_drop_oversize(BusMqttSize::FragmentFirst, r, 1000, &say) && say && r.total == 1, "first part: dropped, counted, said");
        CHECK(bus_mqtt_drop_oversize(BusMqttSize::FragmentRest, r, 1001, &say) && !say && r.total == 1, "second part: dropped, not counted again");
        CHECK(bus_mqtt_drop_oversize(BusMqttSize::FragmentRest, r, 1002, &say) && !say && r.total == 1, "third part: the same");
    }
    {   /* the same counter as a text that does not fit its event: one total, one line in 10 s */
        BusTextRefusals r; bool say = false;
        CHECK(r.note(1000) && r.total == 1, "a text too long for its event");
        CHECK(bus_mqtt_drop_oversize(BusMqttSize::TooLarge, r, 2000, &say) && !say && r.total == 2, "then a too-large message: counted, not said (inside 10 s)");
        CHECK(bus_mqtt_drop_oversize(BusMqttSize::TooLarge, r, 1000 + kBusRefusalLogIntervalUs, &say) && say && r.total == 3, "10 s after the line: said, with the total");
        CHECK(!bus_mqtt_drop_oversize(BusMqttSize::Read, r, 5, &say) && !say && r.total == 3, "a message that is read is no refusal and no count");
    }
    {   /* a sender that repeats a large message cannot fill the log */
        BusTextRefusals r; int lines = 0;
        for (int i = 0; i < 100; i++) { bool say = false; bus_mqtt_drop_oversize(BusMqttSize::TooLarge, r, 1000 + i * 100000LL, &say); lines += say; }
        CHECK(r.total == 100 && lines == 1, "100 large messages in 10 s: all counted, one line (%d)", lines);
    }
    {   /* the topic in the line: printable, bounded */
        char t[16];
        bus_topic_for_log("composeio/global/a", 18, t, sizeof t);
        CHECK(!strcmp(t, "composeio/gl...") && strlen(t) == 15, "a long topic is cut and says so (%s)", t);
        bus_topic_for_log("composeio/g", 11, t, sizeof t);
        CHECK(!strcmp(t, "composeio/g"), "a short topic whole");
        bus_topic_for_log("exactly15chars!", 15, t, sizeof t);
        CHECK(!strcmp(t, "exactly15chars!"), "a topic that exactly fits is not marked");
        bus_topic_for_log("a\x01\n\xff" "b", 5, t, sizeof t);
        CHECK(!strcmp(t, "a???b"), "control and high bytes are shown as ?");
        {   /* a topic of exactly the buffer's size is cut too, and nothing is written past the buffer */
            char g[20]; memset(g, 'Q', sizeof g);
            bus_topic_for_log("ghklmnopqrstuvwx", 16, g, 16);
            CHECK(!strcmp(g, "ghklmnopqrst...") && g[16] == 'Q' && g[19] == 'Q', "a topic of the buffer's size: cut, the guard bytes untouched (%s)", g);
            memset(g, 'Q', sizeof g);
            bus_topic_for_log("ghklmnopqrstuvw", 15, g, 16);
            CHECK(!strcmp(g, "ghklmnopqrstuvw") && g[16] == 'Q', "a topic one under the buffer's size is whole");
        }
        bus_topic_for_log(nullptr, 7, t, sizeof t);
        CHECK(t[0] == '\0', "no topic: nothing");
        memset(t, 'Q', sizeof t);
        bus_topic_for_log("abc", 3, t, 4);
        CHECK(t[0] == 'Q', "a buffer under 5 bytes is left alone");
    }
}

/* many small events beside one large one, and the big slots all taken, in the type a profile build uses
 * (32 regular slots of 96, two big slots of 1026), whatever this build's own setting is */
typedef BusMailbox<32, 96, 2, 1026> ProfileBox;
static BusEventT<1026> pf_ev(const char* ns, size_t len, char fill = 'v') {
    BusEventT<1026> e = {};
    snprintf(e.ns, sizeof e.ns, "%s", ns);
    e.kind = BusEvent::Kind::String;
    memset(e.str, fill, len);
    e.str[len] = '\0';
    e.type = BusMessageType::State;
    return e;
}
static void test_profile_mix() {
    CHECK(ProfileBox::capacity() == 32 && ProfileBox::big_capacity() == 2, "profile box capacities");
    /* the edges of the regular slot: 95 bytes is regular, 96 needs a big slot, 1025 is the most a big slot holds */
    {
        ProfileBox m;
        CHECK(m.post(pf_ev("e95", 95)) && m.post(pf_ev("e96", 96)) && m.post(pf_ev("e1025", 1025)) && m.pending() == 3, "edges stored");
        BusEventT<1026> o = {};
        size_t seen[3] = {0, 0, 0}; int n = 0;
        while (m.poll(&o)) { seen[n < 3 ? n : 2] = strlen(o.str); ++n; }
        CHECK(n == 3 && m.dropped() == 0, "three out");
        size_t sum = seen[0] + seen[1] + seen[2];
        CHECK(sum == 95 + 96 + 1025, "every length intact (%zu)", sum);
    }
    /* 32 small events beside one large one: all 33 arrive whole, none dropped */
    {
        ProfileBox m;
        for (int i = 0; i < 32; ++i) { char ns[16]; snprintf(ns, sizeof ns, "s%02d", i); CHECK(m.post(pf_ev(ns, 20 + i, (char)('a' + i % 26))), "small %d", i); }
        CHECK(m.post(pf_ev("large", 700, 'L')) && m.dropped() == 0 && m.pending() == 33, "33 stored");
        BusEventT<1026> o = {};
        int n = 0, large = 0, small_ok = 0;
        while (m.poll(&o)) {
            ++n;
            if (!strcmp(o.ns, "large")) { large += (strlen(o.str) == 700 && o.str[0] == 'L' && o.str[699] == 'L'); }
            else { int i = atoi(o.ns + 1); small_ok += (strlen(o.str) == (size_t)(20 + i) && o.str[0] == (char)('a' + i % 26)); }
        }
        CHECK(n == 33 && large == 1 && small_ok == 32, "all whole: %d %d %d", n, large, small_ok);
    }
    /* both big slots taken: a third large value is a counted drop, the regular slots still take small ones, and a
     * drained big slot is free again */
    {
        ProfileBox m;
        CHECK(m.post(pf_ev("L1", 500)) && m.post(pf_ev("L2", 500)), "two large");
        CHECK(!m.post(pf_ev("L3", 500)) && m.dropped() == 1, "third large: counted drop");
        for (int i = 0; i < 32; ++i) { char ns[16]; snprintf(ns, sizeof ns, "s%02d", i); CHECK(m.post(pf_ev(ns, 10)), "small beside full big slots %d", i); }
        CHECK(m.pending() == 34, "34 pending: %d", m.pending());
        BusEventT<1026> o = {};
        bool freed = false;
        while (m.poll(&o)) { if (!strcmp(o.ns, "L1") || !strcmp(o.ns, "L2")) { freed = true; break; } }
        CHECK(freed && m.post(pf_ev("L3", 500)), "a drained big slot takes the next large value");
    }
}

int main() {
    printf("bus_mailbox_selftest — coalescing inbound mailbox\n");
    test_coalesce();
    test_retained_flood();
    test_drop_boundary();
    test_concurrent();
    test_span();
    test_plain_layout();
    test_per_transport_caps();
    test_framed_limits();
    test_text_refusal();
    test_message_refusal();
    test_profile_mix();
    test_two_tier();
    printf("\n%d passed, %d failed\n", s_pass, s_fail);
    if (s_fail == 0) { printf("ALL PASS\n"); return 0; }
    return 1;
}

#endif /* MAILBOX_CORPUS_TEST */
