/*
 * bus_head_selftest.cpp -- what a message does that carries a text its reader refuses (env native_bus_head).
 *
 * A message names its sender ("src"), its kind ("type") and sometimes its scope.  When one of those texts is refused
 * by the reader (it does not end, it is too long, has an escape JSON does not have, or bytes that are not UTF-8), the
 * message is dropped whole and counted; the head of the refused text is never read as if it were the whole.  A field
 * that is missing, or is not a string, keeps the default.  The reader itself leaves its buffer empty after a refusal.
 *
 *   pio run -e native_bus_head && .pio/build/native_bus_head/program      Exit 0 = every check passed.
 */
#include "bus_head.h"
#include "bus_text_refusal.h"

#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static std::string q(const std::string& body) { return "\"" + body + "\""; }

/* a buffer of `cap` bytes holding `fill`, and guard bytes after it */
struct Buf {
    char b[96];
    size_t cap;
    Buf(size_t c, const char* fill) : cap(c) { memset(b, 'G', sizeof b); snprintf(b, c, "%s", fill); }
    bool guard_intact() const { for (size_t i = cap; i < sizeof b; i++) if (b[i] != 'G') return false; return true; }
};

/* A literal the reader refuses, and the reason it gives (every kind, for a buffer of 12 bytes or more) */
struct Refusal { const char* what; std::string lit; BusJsonRead why; };
static std::vector<Refusal> refusals(size_t cap) {
    return {
        { "unknown escape",       "\"st\\q\"",                BusJsonRead::BadEscape },
        { "short \\u",            "\"stat\\u00\"",            BusJsonRead::BadEscape },
        { "\\u0000",              "\"heartbeat\\u0000junk\"", BusJsonRead::BadEscape },
        { "\\x",                  "\"heartbeat\\x\"",         BusJsonRead::BadEscape },
        { "lone surrogate",       "\"ab\\ud800\"",            BusJsonRead::BadEscape },
        { "does not end",         "\"state",                  BusJsonRead::Unterminated },
        { "ends in a backslash",  "\"state\\",                BusJsonRead::Unterminated },
        { "not UTF-8",            std::string("\"ab\xff") + "\"", BusJsonRead::BadText },
        { "too long",             q(std::string(cap, 'a')),   BusJsonRead::TooLong },
        { "much too long",        q(std::string(cap + 80, 'a')), BusJsonRead::TooLong },
    };
}

/* ---- rule 1: the reader leaves its buffer empty after a literal it began and refused; it leaves it alone for a non-string ---- */
static void reader_buffer() {
    for (size_t cap : { (size_t)12, (size_t)24, (size_t)48 }) {
        for (const Refusal& r : refusals(cap)) {
            Buf b(cap, "state");
            const BusJsonRead got = bus_json_read(r.lit.c_str(), b.b, cap);
            CHECK(got == r.why);
            CHECK(b.b[0] == '\0');
            CHECK(b.guard_intact());
            Buf s(cap, "state");
            CHECK(!bus_json_string(r.lit.c_str(), s.b, cap) && s.b[0] == '\0' && s.guard_intact());
        }
    }
    { Buf b(1, "x"); CHECK(bus_json_read("\"a\"", b.b, 1) == BusJsonRead::TooLong && b.b[0] == '\0' && b.guard_intact()); }
    /* not a string literal: nothing is touched, because the caller put a default there */
    for (const char* v : { "12", "null", "true", "{\"a\":1}", "[1]", "", "x" }) {
        Buf b(24, "state");
        CHECK(bus_json_read(v, b.b, 24) == BusJsonRead::NotString && strcmp(b.b, "state") == 0 && b.guard_intact());
    }
    { Buf b(24, "state"); CHECK(bus_json_read(nullptr, b.b, 24) == BusJsonRead::NotString && strcmp(b.b, "state") == 0); }
    /* a whole text is still read, at the exact room */
    { Buf b(24, "state"); CHECK(bus_json_read(q(std::string(23, 'a')).c_str(), b.b, 24) == BusJsonRead::Ok && strlen(b.b) == 23 && b.guard_intact()); }
}

/* ---- type ---- */
static void type_field() {
    BusMessageType t = BusMessageType::Ack;
    /* known names */
    { Buf b(24, ""); BusHeadAnswer a = bus_head_type("\"state\"", b.b, 24, &t); CHECK(a.say == BusHeadSay::Use && t == BusMessageType::State); }
    { Buf b(24, ""); BusHeadAnswer a = bus_head_type("\"heartbeat\"", b.b, 24, &t); CHECK(a.say == BusHeadSay::Use && t == BusMessageType::Heartbeat); }
    { Buf b(24, ""); BusHeadAnswer a = bus_head_type("\"event\"", b.b, 24, &t); CHECK(a.say == BusHeadSay::Use && t == BusMessageType::Event); }
    /* missing, or not a string: a state, as before */
    for (const char* v : { (const char*)nullptr, "12", "null", "true", "[1]", "{}" }) {
        t = BusMessageType::Ack;
        Buf b(24, "");
        BusHeadAnswer a = bus_head_type(v, b.b, 24, &t);
        CHECK(a.say == BusHeadSay::Use && t == BusMessageType::State && b.guard_intact());
    }
    /* a well-formed name nobody knows: dropped, not counted */
    { Buf b(24, ""); CHECK(bus_head_type("\"bogus\"", b.b, 24, &t).say == BusHeadSay::Unknown); }
    { Buf b(24, ""); CHECK(bus_head_type("\"\"", b.b, 24, &t).say == BusHeadSay::Unknown); }
    /* the exact room: 23 bytes is whole (and unknown), 24 is refused */
    { Buf b(24, ""); CHECK(bus_head_type(q(std::string(23, 'a')).c_str(), b.b, 24, &t).say == BusHeadSay::Unknown && b.guard_intact()); }
    { Buf b(24, ""); BusHeadAnswer a = bus_head_type(q(std::string(24, 'a')).c_str(), b.b, 24, &t);
      CHECK(a.say == BusHeadSay::Refused && a.field == BusHeadField::Type && a.why == BusJsonRead::TooLong && b.guard_intact()); }
    /* every refusal: dropped whole and counted, whatever the head of the text says */
    for (const Refusal& r : refusals(24)) {
        t = BusMessageType::Ack;
        Buf b(24, "");
        BusHeadAnswer a = bus_head_type(r.lit.c_str(), b.b, 24, &t);
        CHECK(a.say == BusHeadSay::Refused && a.field == BusHeadField::Type && a.why == r.why);
        CHECK(b.guard_intact());
    }
}

/* ---- src ---- */
static void src_field() {
    const std::string own = "cyd-01";
    { Buf b(48, "x"); BusHeadAnswer a = bus_head_src(q(own).c_str(), b.b, 48); CHECK(a.say == BusHeadSay::Use && own == b.b); }
    /* missing, or not a string: no sender */
    for (const char* v : { (const char*)nullptr, "12", "null", "true", "[1]" }) {
        Buf b(48, "x");
        BusHeadAnswer a = bus_head_src(v, b.b, 48);
        CHECK(a.say == BusHeadSay::Use && b.b[0] == '\0' && b.guard_intact());
    }
    /* the exact room: 47 bytes is a sender, 48 is too long to be this board (its id is shorter than the room) and goes on as another's */
    { Buf b(48, "x"); BusHeadAnswer a = bus_head_src(q(std::string(47, 's')).c_str(), b.b, 48); CHECK(a.say == BusHeadSay::Use && strlen(b.b) == 47 && b.guard_intact()); }
    { Buf b(48, "x"); BusHeadAnswer a = bus_head_src(q(std::string(48, 's')).c_str(), b.b, 48);
      CHECK(a.say == BusHeadSay::Use && b.b[0] == '\0' && b.guard_intact()); }
    { Buf b(48, "x"); BusHeadAnswer a = bus_head_src(q(own + std::string(60, 'z')).c_str(), b.b, 48);
      CHECK(a.say == BusHeadSay::Use && own != b.b && b.b[0] == '\0'); }
    /* the other refusals: the message is dropped whole and counted; a sender cut at the fault must not equal this board */
    for (const Refusal& r : refusals(48)) {
        if (r.why == BusJsonRead::TooLong) continue;
        Buf b(48, "x");
        BusHeadAnswer a = bus_head_src(r.lit.c_str(), b.b, 48);
        CHECK(a.say == BusHeadSay::Refused && a.field == BusHeadField::Src && a.why == r.why && b.guard_intact());
    }
    { Buf b(48, "x"); BusHeadAnswer a = bus_head_src("\"cyd-01\\q\"", b.b, 48); CHECK(a.say == BusHeadSay::Refused && own != b.b); }
    { Buf b(48, "x"); BusHeadAnswer a = bus_head_src("\"cyd-01\\u0000x\"", b.b, 48); CHECK(a.say == BusHeadSay::Refused && own != b.b); }
    { Buf b(48, "x"); BusHeadAnswer a = bus_head_src("\"cyd-01", b.b, 48); CHECK(a.say == BusHeadSay::Refused && own != b.b); }
}

/* ---- scope (read only when the topic has none) ---- */
static void scope_field() {
    { Buf b(12, "x"); BusHeadAnswer a = bus_head_scope("\"global\"", b.b, 12); CHECK(a.say == BusHeadSay::Use && !strcmp(b.b, "global")); }
    for (const char* v : { (const char*)nullptr, "12", "null", "true", "[1]" }) {
        Buf b(12, "x");
        BusHeadAnswer a = bus_head_scope(v, b.b, 12);
        CHECK(a.say == BusHeadSay::Use && b.b[0] == '\0' && b.guard_intact());
    }
    { Buf b(12, "x"); CHECK(bus_head_scope("\"\"", b.b, 12).say == BusHeadSay::Use && b.b[0] == '\0'); }
    /* the exact room: 11 bytes whole, 12 refused */
    { Buf b(12, "x"); BusHeadAnswer a = bus_head_scope(q(std::string(11, 'a')).c_str(), b.b, 12); CHECK(a.say == BusHeadSay::Use && strlen(b.b) == 11 && b.guard_intact()); }
    { Buf b(12, "x"); BusHeadAnswer a = bus_head_scope(q(std::string(12, 'a')).c_str(), b.b, 12);
      CHECK(a.say == BusHeadSay::Refused && a.field == BusHeadField::Scope && a.why == BusJsonRead::TooLong && b.guard_intact()); }
    for (const Refusal& r : refusals(12)) {
        Buf b(12, "x");
        BusHeadAnswer a = bus_head_scope(r.lit.c_str(), b.b, 12);
        CHECK(a.say == BusHeadSay::Refused && a.field == BusHeadField::Scope && a.why == r.why && b.guard_intact());
    }
}

/* ---- the board's own id always fits the room of src, so a src that is too long is never this board ---- */
static void own_id_fits() {
    static_assert(kBusHeadSrcCap == 48, "src holds 47 bytes");
    const size_t client_id_cap = 32;       /* s_client_id[32] in bus_mqtt.cpp: at most 31 bytes */
    CHECK(client_id_cap - 1 < kBusHeadSrcCap - 1);
    char id[32]; memset(id, 'i', 31); id[31] = 0;
    Buf b(kBusHeadSrcCap, "");
    BusHeadAnswer a = bus_head_src(q(id).c_str(), b.b, kBusHeadSrcCap);
    CHECK(a.say == BusHeadSay::Use && !strcmp(b.b, id));
}

int main() {
    reader_buffer();
    type_field();
    src_field();
    scope_field();
    own_id_fits();
    printf("native_bus_head: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
