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
#include "bus_text_refusal.h"
#include "bus_transport.h"
#include "compose_scene.h"

#include <cstdio>
#include <cstring>
#include <string>
#include <cstdint>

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
    /* a refused text and a null next to each other.  The receive code reads the decode result in one switch: Oversize is
     * dropped before anything is written, the empty value is the null, and neither leaves anything behind for the next. */
    {
        double num = -1;
        char room[16];
        memset(room, 0, sizeof room);
        snprintf(room, sizeof room, "%s", "keep");
        uint8_t text[64];
        const size_t fits = bus_value_encode_str(std::string(15, 'a').c_str(), text, sizeof text);      /* 15 bytes: fits */
        CHECK(bus_value_decode(text, fits, &num, room, sizeof room) == BusValueKind::String && strlen(room) == 15);
        snprintf(room, sizeof room, "%s", "keep");
        const size_t over = bus_value_encode_str(std::string(16, 'b').c_str(), text, sizeof text);      /* 16 bytes: one too many */
        CHECK(bus_value_decode(text, over, &num, room, sizeof room) == BusValueKind::Oversize);
        CHECK(!strcmp(room, "keep"));                                                                /* nothing written */
        CHECK(bus_value_decode(nullptr, 0, &num, room, sizeof room) == BusValueKind::None);          /* a null after the refusal */
        CHECK(!strcmp(room, "keep"));
        CHECK(bus_value_decode(text, over, &num, room, sizeof room) == BusValueKind::Oversize);      /* the refusal after a null */
        CHECK(bus_value_decode(nullptr, 0, &num, room, sizeof room) == BusValueKind::None);
        const uint8_t hi[] = {2, 'h', 'i'};
        CHECK(bus_value_decode(hi, sizeof hi, &num, room, sizeof room) == BusValueKind::String && !strcmp(room, "hi"));
        BusTextRefusals r;                                                  /* a null is not a refusal: only note() counts */
        CHECK(r.note(0) && r.total == 1);
        CHECK(!r.note(1000) && r.total == 2);
        CHECK(bus_value_decode(nullptr, 0, &num, room, sizeof room) == BusValueKind::None && r.total == 2);
    }
    /* the mailbox with big slots (a build that carries a long text) and a null */
    {
        typedef BusMailbox<2, 96, 1, 1024> BigBox;
        typedef BusEventT<1024> Arr;
        const std::string longtext(500, 'x');
        BigBox m;
        Arr e;
        CHECK(m.post(make<Arr>("a/x", BusEvent::Kind::String, 0, false, longtext.c_str())));        /* a long text in the big slot */
        CHECK(m.post(make<Arr>("a/x", BusEvent::Kind::Null)));                                      /* then a null: the last word wins */
        CHECK(m.pending() == 1);
        CHECK(m.poll(&e) && e.kind == BusEvent::Kind::Null && e.str[0] == '\0' && !strcmp(e.ns, "a/x"));
        CHECK(!m.poll(&e) && m.dropped() == 0);

        CHECK(m.post(make<Arr>("a/x", BusEvent::Kind::Null)));                                      /* a null, then a long text */
        CHECK(m.post(make<Arr>("a/x", BusEvent::Kind::String, 0, false, longtext.c_str())));        /* moves to the big slot */
        CHECK(m.pending() == 1);
        CHECK(m.poll(&e) && e.kind == BusEvent::Kind::String && strlen(e.str) == 500);

        CHECK(m.post(make<Arr>("a/y", BusEvent::Kind::String, 0, false, longtext.c_str())));        /* the big slot is taken ... */
        CHECK(m.post(make<Arr>("a/n1", BusEvent::Kind::Null)));                                     /* ... and nulls need only a small one */
        CHECK(m.post(make<Arr>("a/n2", BusEvent::Kind::Null)));
        CHECK(m.pending() == 3 && m.dropped() == 0);
        CHECK(!m.post(make<Arr>("a/z", BusEvent::Kind::Null)));                                     /* everything taken: a counted drop */
        CHECK(m.dropped() == 1);
        int nulls = 0, texts = 0;
        while (m.poll(&e)) {
            if (e.kind == BusEvent::Kind::Null && e.str[0] == '\0') ++nulls;
            if (e.kind == BusEvent::Kind::String && strlen(e.str) == 500) ++texts;
        }
        CHECK(nulls == 2 && texts == 1);

        CHECK(m.post(make<Arr>("a/f", BusEvent::Kind::Number, 1)));                                 /* small slots full of numbers ... */
        CHECK(m.post(make<Arr>("a/g", BusEvent::Kind::Number, 2)));
        CHECK(m.post(make<Arr>("a/n", BusEvent::Kind::Null)));                                      /* ... a null takes the free big slot */
        CHECK(m.pending() == 3);
        int seen = 0;
        while (m.poll(&e)) {
            if (!strcmp(e.ns, "a/n")) { CHECK(e.kind == BusEvent::Kind::Null && e.str[0] == '\0'); ++seen; }
        }
        CHECK(seen == 1);
    }
    printf("%d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
