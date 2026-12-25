/*
 * bus_null_selftest.cpp -- the bus null as an event (env native_bus_null).
 *
 * What a null is on the way from a transport to a consumer: its own kind, kept by the one-event copy, kept by the
 * mailbox (the last word on a name wins, and the last word may be a null), and never a value.  The scene's answer to
 * a null is native_null_unset; the receive code of the transports is chip code (compiled, not run here); what the
 * framed wire's empty value decodes to, next to the values it must not be taken for, is checked below.
 *
 *   pio run -e native_bus_null && .pio/build/native_bus_null/program      Exit 0 = every check passed.
 */
#include "bus_frame.h"
#include "bus_mailbox.h"
#include "bus_transport.h"
#include "compose_scene.h"

#include <cstdio>
#include <cstring>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static_assert((int)BusEvent::Kind::Number == 0 && (int)BusEvent::Kind::Bool == 1 && (int)BusEvent::Kind::String == 2,
              "the kinds the control consumers compare against keep their values");
static_assert((int)BusEvent::Kind::Null == kSceneKindNull, "the scene's null kind is the event's null kind");

template <class E>
static E make(const char* ns, BusEvent::Kind k, double num = 0, bool b = false, const char* str = "") {
    E e;
    memset(&e, 0, sizeof e);
    snprintf(e.ns, sizeof e.ns, "%s", ns);
    e.kind = k;
    e.num = num;
    e.b = b;
    snprintf(e.str, sizeof e.str, "%s", str);
    return e;
}

typedef BusMailbox<4> Box;

int main() {
    /* the copy between two sizes keeps the kind and the empty text of a null */
    {
        BusEventT<96> small = make<BusEventT<96>>("a/n", BusEvent::Kind::Null);
        BusEventT<1024> big;
        memset(&big, 0x55, sizeof big);
        bus_event_copy(&big, small);
        CHECK(big.kind == BusEvent::Kind::Null && big.str[0] == '\0' && big.num == 0 && !big.b);
        BusEventT<96> back;
        memset(&back, 0x55, sizeof back);
        bus_event_copy(&back, big);
        CHECK(back.kind == BusEvent::Kind::Null && back.str[0] == '\0');
        BusEvent same = make<BusEvent>("a/n", BusEvent::Kind::Null), out;
        bus_event_copy(&out, same);
        CHECK(out.kind == BusEvent::Kind::Null);
    }
    /* the mailbox: the last word on a name wins */
    {
        Box m;
        CHECK(m.post(make<BusEvent>("a/x", BusEvent::Kind::String, 0, false, "hello")));
        CHECK(m.post(make<BusEvent>("a/x", BusEvent::Kind::Null)));               /* value, then null */
        CHECK(m.pending() == 1);
        BusEvent e;
        CHECK(m.poll(&e) && e.kind == BusEvent::Kind::Null && e.str[0] == '\0' && !strcmp(e.ns, "a/x"));
        CHECK(!m.poll(&e));

        CHECK(m.post(make<BusEvent>("a/x", BusEvent::Kind::Null)));               /* null, then value */
        CHECK(m.post(make<BusEvent>("a/x", BusEvent::Kind::Number, 7)));
        CHECK(m.pending() == 1);
        CHECK(m.poll(&e) && e.kind == BusEvent::Kind::Number && e.num == 7);

        CHECK(m.post(make<BusEvent>("a/x", BusEvent::Kind::Null)));               /* null, null */
        CHECK(m.post(make<BusEvent>("a/x", BusEvent::Kind::Null)));
        CHECK(m.pending() == 1);
        CHECK(m.poll(&e) && e.kind == BusEvent::Kind::Null);

        CHECK(m.post(make<BusEvent>("a/x", BusEvent::Kind::Null)));               /* two names: two events */
        CHECK(m.post(make<BusEvent>("a/y", BusEvent::Kind::String, 0, false, "")));
        CHECK(m.pending() == 2);
        int nulls = 0, texts = 0;
        while (m.poll(&e)) {
            if (e.kind == BusEvent::Kind::Null) ++nulls;
            if (e.kind == BusEvent::Kind::String && e.str[0] == '\0') ++texts;   /* the empty text stays a text */
        }
        CHECK(nulls == 1 && texts == 1);
    }
    /* a null takes a slot like any event, and a full mailbox refuses a new name, as before */
    {
        Box m;
        for (int i = 0; i < Box::capacity(); i++) {
            char ns[16]; snprintf(ns, sizeof ns, "n/%d", i);
            CHECK(m.post(make<BusEvent>(ns, BusEvent::Kind::Null)));
        }
        CHECK(!m.post(make<BusEvent>("n/extra", BusEvent::Kind::Null)));
        CHECK(m.dropped() == 1);
    }
    /* the framed wire (UART, CAN): the null is the empty value, and it is told apart from the values next to it.
     * bus_uart.cpp and bus_can.cpp deliver a State with an empty value as a Null event; any other decode is as before. */
    {
        double num = -1;
        char str[16] = "keep";
        CHECK(bus_value_decode(nullptr, 0, &num, str, sizeof str) == BusValueKind::None);   /* Python: encode_value(None) = b"" */
        const uint8_t unknown[] = {0xFD};
        CHECK(bus_value_decode(unknown, 1, &num, str, sizeof str) == BusValueKind::Unknown);   /* "I do not know" is not a null */
        const uint8_t zero[] = {0x00};
        CHECK(bus_value_decode(zero, 1, &num, str, sizeof str) == BusValueKind::Number && num == 0);   /* 0 is a value */
        const uint8_t hello[] = {5, 'h', 'e', 'l', 'l', 'o'};
        CHECK(bus_value_decode(hello, sizeof hello, &num, str, sizeof str) == BusValueKind::String && !strcmp(str, "hello"));
    }
    printf("%d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
