/*
 * bus_head_selftest.cpp -- what a message does that carries a text its reader refuses (env native_bus_head).
 *
 * A message names its sender ("src"), its kind ("type") and sometimes its scope.  When one of those texts is refused
 * by the reader (it does not end, it is too long, has an escape JSON does not have, or bytes that are not UTF-8), the
 * message is dropped whole and counted; the head of the refused text is never read as if it were the whole.  A field
 * that is missing, or is not a string, keeps the default.  The reader itself leaves its buffer empty after a refusal.
 *
 * The step handle_data calls (bus_head_decide) is run here whole, against a real BusTextRefusals: the order of its
 * decisions, that a refused message is counted exactly once and any other not at all, and when its log line is due.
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

/* ---- the step handle_data calls: bus_head_decide ---- */
struct Rig {
    BusTextRefusals refused;
    int64_t now = 1000000;
    const char* own = "cyd-01";
    const char* confirm = "";
    BusHeadResult r;
    long counted = 0;         /* the change of refused.total by the last message */
    void send(const std::string& topic, const std::string& payload, bool quiet_gap = false) {
        if (!quiet_gap) now += 20 * 1000000LL;          /* past the 10 s rule: every refusal is also due a line */
        const uint32_t before = refused.total;
        BusHeadIn in = { payload.c_str(), topic.c_str(), (int)topic.size(), own, confirm };
        bus_head_decide(in, refused, now, r);
        counted = (long)(refused.total - before);
    }
    bool on() const { return r.go == BusHeadGo::GoOn; }
};
static const std::string kTopic = "composeio/global/x/y";        /* a topic with a scope */
static const std::string kNoScope = "x/y";                       /* a topic with none: the payload's scope is read */
static std::string msg(const std::string& src, const std::string& type, const std::string& scope = "") {
    std::string m = "{\"ns\":\"x/y\",";
    if (!src.empty()) m += "\"src\":" + src + ",";
    if (!type.empty()) m += "\"type\":" + type + ",";
    if (!scope.empty()) m += "\"scope\":" + scope + ",";
    return m + "\"val\":7}";
}
/* the message is dropped, counted once, and names the field and the reason */
static void dropped_counted(Rig& g, const std::string& topic, const std::string& payload, BusHeadField f, BusJsonRead why) {
    g.send(topic, payload);
    const bool ok = !g.on() && g.r.refused && g.counted == 1 && g.r.log_due && g.r.field == f && g.r.why == why;
    if (!ok) printf("  message: %s  got field %d why %d, wanted field %d why %d\n", payload.c_str(), (int)g.r.field, (int)g.r.why, (int)f, (int)why);
    CHECK(ok);
}
static void dropped_quietly(Rig& g, const std::string& topic, const std::string& payload) {
    g.send(topic, payload);
    CHECK(!g.on() && !g.r.refused && g.counted == 0 && !g.r.log_due);
}
static void goes_on(Rig& g, const std::string& topic, const std::string& payload) {
    g.send(topic, payload);
    CHECK(g.on() && !g.r.refused && g.counted == 0 && !g.r.log_due);
}

static void step_defaults_and_plain_messages() {
    Rig g;
    goes_on(g, kTopic, msg("\"other\"", "\"state\""));
    CHECK(g.r.type == BusMessageType::State && !strcmp(g.r.scope, "global"));
    goes_on(g, kTopic, msg("\"other\"", "\"heartbeat\""));
    CHECK(g.r.type == BusMessageType::Heartbeat);
    goes_on(g, kTopic, msg("", ""));                              /* missing src and type: the defaults */
    CHECK(g.r.type == BusMessageType::State);
    goes_on(g, kTopic, msg("12", "\"state\""));                   /* src not a string */
    goes_on(g, kTopic, msg("\"other\"", "null"));                 /* type not a string: state */
    CHECK(g.r.type == BusMessageType::State);
    goes_on(g, kNoScope, msg("\"other\"", "\"state\"", "\"local\""));
    CHECK(!strcmp(g.r.scope, "local"));
    goes_on(g, kNoScope, msg("\"other\"", "\"state\""));          /* no scope anywhere: empty */
    CHECK(g.r.scope[0] == '\0');
    goes_on(g, kNoScope, msg("\"other\"", "\"state\"", "7"));     /* scope not a string: empty */
    CHECK(g.r.scope[0] == '\0');
    /* a message that is not a state or a heartbeat: dropped, not counted */
    dropped_quietly(g, kTopic, msg("\"other\"", "\"event\""));
    dropped_quietly(g, kTopic, msg("\"other\"", "\"bogus\""));    /* a well-formed type nobody knows */
}

static void step_counts_every_refusal_once() {
    const std::vector<Refusal> bad = refusals(24);
    for (const Refusal& b : bad) {
        if (b.why == BusJsonRead::TooLong) continue;              /* a src that is only too long goes on: tested below */
        if (b.why == BusJsonRead::Unterminated) continue;         /* only at the end of the payload: tested below */
        Rig g;
        dropped_counted(g, kTopic, msg("\"other\"", b.lit), BusHeadField::Type, b.why);
        dropped_counted(g, kNoScope, msg("\"other\"", "\"state\"", b.lit), BusHeadField::Scope, b.why);
        if (b.lit.size() < 40) dropped_counted(g, kTopic, msg(b.lit, "\"state\""), BusHeadField::Src, b.why);
    }
    Rig g;
    dropped_counted(g, kTopic, msg("\"other\"", q(std::string(24, 't'))), BusHeadField::Type, BusJsonRead::TooLong);
    dropped_counted(g, kNoScope, msg("\"other\"", "\"state\"", q(std::string(12, 's'))), BusHeadField::Scope, BusJsonRead::TooLong);
    goes_on(g, kNoScope, msg("\"other\"", "\"state\"", q(std::string(11, 's'))));       /* 11 bytes fit */
    CHECK(strlen(g.r.scope) == 11);
    dropped_quietly(g, kTopic, msg("\"other\"", q(std::string(23, 't'))));           /* 23 bytes fit: well-formed, nobody knows it */
    /* the total is the number of refused messages, whatever else came between */
    Rig h;
    h.send(kTopic, msg("\"other\"", "\"st\\q\"")); h.send(kTopic, msg("\"other\"", "\"state\""));
    h.send(kTopic, msg("\"a\\q\"", "\"state\"")); h.send(kTopic, msg("\"cyd-01\"", "\"state\""));
    h.send(kTopic, msg("\"other\"", "\"bogus\""));
    CHECK(h.refused.total == 2);
    /* two refused texts in one message: counted once, and the first in the order of the step is the one named */
    Rig k;
    dropped_counted(k, kNoScope, msg("\"a\\q\"", "\"b\\q\"", "\"c\\q\""), BusHeadField::Src, BusJsonRead::BadEscape);
    dropped_counted(k, kNoScope, msg("\"other\"", "\"b\\q\"", "\"c\\u00\""), BusHeadField::Type, BusJsonRead::BadEscape);
    CHECK(k.refused.total == 2);
    /* a refused scope beside a scope in the topic is not read */
    goes_on(k, kTopic, msg("\"other\"", "\"state\"", "\"a\\q\""));
    /* a type that is no state or heartbeat is dropped before the scope is read: not counted though the scope is bad */
    dropped_quietly(k, kNoScope, msg("\"other\"", "\"event\"", "\"a\\q\""));
    /* the own echo is dropped before the type is read: not counted though the type is bad */
    dropped_quietly(k, kTopic, msg("\"cyd-01\"", "\"b\\q\""));
    /* but a refused src is counted before the echo test: a src with the own id and a fault is not the own echo */
    dropped_counted(k, kTopic, msg("\"cyd-01\\q\"", "\"state\""), BusHeadField::Src, BusJsonRead::BadEscape);
    dropped_counted(k, kTopic, msg("\"cyd-01\\u0000x\"", "\"state\""), BusHeadField::Src, BusJsonRead::BadEscape);
    dropped_counted(k, kTopic, "{\"type\":\"state\",\"src\":\"cyd-01", BusHeadField::Src, BusJsonRead::Unterminated);
    /* a text that does not end by the end of the payload (a quote in the next field would close it) */
    dropped_counted(k, kTopic, "{\"type\":\"state\",\"src\":\"other", BusHeadField::Src, BusJsonRead::Unterminated);
    dropped_counted(k, kTopic, "{\"src\":\"other\",\"type\":\"state", BusHeadField::Type, BusJsonRead::Unterminated);
    dropped_counted(k, kNoScope, "{\"src\":\"other\",\"type\":\"state\",\"scope\":\"glo", BusHeadField::Scope, BusJsonRead::Unterminated);
    dropped_counted(k, kNoScope, "{\"src\":\"other\",\"type\":\"state\",\"scope\":\"glo\\", BusHeadField::Scope, BusJsonRead::Unterminated);
}

static void step_says_when_a_line_is_due() {
    Rig g;
    g.now = 5000000;
    g.send(kTopic, msg("\"other\"", "\"st\\q\""), true);          /* the first: due */
    CHECK(g.r.refused && g.r.log_due && g.refused.total == 1);
    g.now += 1000000;
    g.send(kTopic, msg("\"other\"", "\"st\\q\""), true);          /* 1 s later: counted, no line */
    CHECK(g.r.refused && !g.r.log_due && g.counted == 1 && g.refused.total == 2);
    g.now += kBusRefusalLogIntervalUs - 1000001;                  /* one microsecond short of 10 s since the line */
    g.send(kTopic, msg("\"a\\q\"", "\"state\""), true);
    CHECK(g.r.refused && !g.r.log_due && g.refused.total == 3);
    g.now += 1;                                                    /* exactly 10 s: due again */
    g.send(kTopic, msg("\"other\"", "\"state\"", ""), true);       /* a good message: no count, no line */
    CHECK(g.on() && !g.r.log_due && g.refused.total == 3);
    g.send(kTopic, msg("\"a\\q\"", "\"state\""), true);
    CHECK(g.r.refused && g.r.log_due && g.refused.total == 4);
    /* a message that is dropped and not counted never makes a line, and does not use up the line that is due */
    Rig h;
    h.send(kTopic, msg("\"cyd-01\"", "\"state\"")); h.send(kTopic, msg("\"other\"", "\"bogus\""));
    CHECK(!h.r.log_due && h.refused.total == 0 && !h.refused.logged);
}

static void step_own_echo_and_confirm() {
    Rig g;
    dropped_quietly(g, kTopic, msg("\"cyd-01\"", "\"state\""));
    goes_on(g, kTopic, msg("\"cyd-02\"", "\"state\""));
    goes_on(g, kTopic, msg("\"cyd-0\"", "\"state\""));
    goes_on(g, kTopic, msg("\"cyd-011\"", "\"state\""));
    goes_on(g, kTopic, msg("", "\"state\""));                     /* a missing src is nobody's echo */
    /* an own id of 31 bytes, the longest the board can have, is still known */
    char id[32]; memset(id, 'i', 31); id[31] = 0;
    g.own = id;
    dropped_quietly(g, kTopic, msg(q(id), "\"state\""));
    goes_on(g, kTopic, msg(q(std::string(30, 'i')), "\"state\""));
    goes_on(g, kTopic, msg(q(std::string(47, 'o')), "\"state\""));
    g.own = "";                                                    /* an empty own id: no src is its echo but an empty one */
    goes_on(g, kTopic, msg("\"other\"", "\"state\""));
    g.own = nullptr;
    goes_on(g, kTopic, msg("\"cyd-01\"", "\"state\""));
    /* the confirm exception: only on the confirm name, from the payload or else from the topic */
    Rig c;
    c.confirm = "_device/cyd-01/bus_confirm";
    goes_on(c, kTopic, "{\"ns\":\"_device/cyd-01/bus_confirm\",\"src\":\"cyd-01\",\"type\":\"state\",\"val\":\"5\"}");
    goes_on(c, "composeio/global/_device/cyd-01/bus_confirm", "{\"src\":\"cyd-01\",\"type\":\"state\",\"val\":\"5\"}");
    dropped_quietly(c, kTopic, "{\"ns\":\"x/y\",\"src\":\"cyd-01\",\"type\":\"state\",\"val\":\"5\"}");
    dropped_quietly(c, "composeio/global/_device/cyd-01/bus_confirm2", "{\"src\":\"cyd-01\",\"type\":\"state\",\"val\":1}");
    /* the payload's name wins over the topic's, as everywhere */
    dropped_quietly(c, "composeio/global/_device/cyd-01/bus_confirm", "{\"ns\":\"x/y\",\"src\":\"cyd-01\",\"type\":\"state\"}");
    /* a name that is refused (it does not end, bad escape, too long) is not the confirm name: the echo is dropped */
    dropped_quietly(c, "composeio/global/_device/cyd-01/bus_confirm", "{\"src\":\"cyd-01\",\"type\":\"state\",\"ns\":\"_device/cyd-01/bus_confirm");
    dropped_quietly(c, "composeio/global/_device/cyd-01/bus_confirm", "{\"ns\":\"_device/cyd-01/bus_confirm\\q\",\"src\":\"cyd-01\",\"type\":\"state\"}");
    /* another sender on the confirm name is not an echo, whatever the exception */
    goes_on(c, kTopic, "{\"ns\":\"_device/cyd-01/bus_confirm\",\"src\":\"other\",\"type\":\"state\"}");
    /* no confirm name: every echo is dropped */
    Rig d;
    d.confirm = nullptr;
    dropped_quietly(d, kTopic, "{\"ns\":\"_device/cyd-01/bus_confirm\",\"src\":\"cyd-01\",\"type\":\"state\"}");
    d.confirm = "";
    dropped_quietly(d, kTopic, "{\"ns\":\"\",\"src\":\"cyd-01\",\"type\":\"state\"}");
    CHECK(c.refused.total == 0 && d.refused.total == 0 && g.refused.total == 0);
}

/* A src over the room goes on as another sender's.  What the reader does with the text of src, from left to right, with
 * a room of 47 bytes (48 with the terminator): see step_src_at_the_edge_of_the_room for the edge.  Far past the room,
 * whatever follows is never seen.  One pin, so that a change of that rule is a decision. */
static void step_src_over_the_room() {
    Rig g;
    goes_on(g, kTopic, msg(q(std::string(47, 's')), "\"state\""));      /* 47 fit */
    goes_on(g, kTopic, msg(q(std::string(48, 's')), "\"state\""));      /* only too long */
    goes_on(g, kTopic, msg(q("cyd-01" + std::string(60, 'z')), "\"state\""));     /* the own id and more: another sender */
    goes_on(g, kTopic, msg("\"" + std::string(60, 's') + "\\q\"", "\"state\""));  /* too long and broken after the room */
    goes_on(g, kTopic, msg("\"" + std::string(60, 's'), "\"state\""));            /* too long and never ends: next field is cut in the text */
    goes_on(g, kTopic, msg("\"" + std::string(50, 's') + "\\u0000\"", "\"state\""));
    goes_on(g, kTopic, msg("\"s\xff" + std::string(60, 's') + "\"", "\"state\""));     /* not UTF-8 inside the room, but too long first */
    CHECK(g.refused.total == 0);
    /* a bad escape inside the room is met before the room ends: refused, however long the rest */
    dropped_counted(g, kTopic, msg("\"s\\q" + std::string(60, 's') + "\"", "\"state\""), BusHeadField::Src, BusJsonRead::BadEscape);
    dropped_counted(g, kTopic, msg("\"s\xff\"", "\"state\""), BusHeadField::Src, BusJsonRead::BadText);   /* short and not UTF-8 */
}

/* The edge of the room of src.  The reader takes the text from left to right (bus_json_read_into):
 *   - a bad escape (one JSON does not have, a short \u, \u0000, a lone surrogate), a backslash at the end of the payload,
 *     or a payload that ends before the closing quote, met before the room is full or exactly when it has just been
 *     filled (after 47 bytes), refuses the src: the message is dropped and counted;
 *   - a src that passes the room first (a 48th plain byte, or an escape that is good but would decode past byte 47)
 *     goes on as another sender's, with an empty src, whatever follows;
 *   - bytes that are not UTF-8 are judged only when the text has ended inside the room.
 * Each case is built at 46, 47 and 48 bytes. */
static void step_src_at_the_edge_of_the_room() {
    struct Tail { const char* what; std::string text; bool closed; };
    const std::vector<Tail> tails = {
        { "closes",               "\"",            true },
        { "bad escape \\q",       "\\q\"",         true },
        { "\\u0000",              "\\u0000\"",     true },
        { "lone surrogate",       "\\ud800\"",     true },
        { "short \\u",            "\\u00\"",       true },
        { "good escape \\n",      "\\n\"",         true },
        { "good escape \\u00e9",  "\\u00e9\"",     true },
        { "plain byte",           "x\"",           true },
        { "not UTF-8",            "\xff\"",         true },
        { "backslash at the end", "\\",           false },
        { "no closing quote",     "",             false },
    };
    /* expected[tail][0 .. 2] for 46, 47 and 48 bytes: 'o' = goes on, 'B' BadEscape, 'U' Unterminated, 'T' BadText */
    const char* expected[] = {
        "ooo",   /* closes: 46 and 47 fit; 48 is only too long */
        "BBo",   /* bad escape: met inside the room or exactly at its end: refused; after 48 bytes the 48th byte came first */
        "BBo",
        "BBo",
        "BBo",
        "ooo",   /* 46 + 1 = 47 fits; 47 + 1 and 48 + 1 are too long: goes on */
        "ooo",   /* 46 + 2 does not fit, 47 + 2 does not fit */
        "ooo",   /* 46 + 1 = 47 fits; 47 + 1 is too long; 48 is too long */
        "Too",   /* 46 bytes then 0xff: the text ended in the room, so it is judged; at 47 or 48 the room is passed first */
        "UUo",   /* a backslash at the end of the payload */
        "UUo",   /* the payload ends before the closing quote */
    };
    const size_t sizes[] = { 46, 47, 48 };
    for (size_t t = 0; t < tails.size(); t++) {
        for (size_t k = 0; k < 3; k++) {
            Rig g;
            const std::string pre = "{\"ns\":\"x/y\",\"type\":\"state\",\"val\":7,\"src\":\"" + std::string(sizes[k], 's') + tails[t].text;
            g.send(kTopic, tails[t].closed ? pre + "}" : pre);
            const char want = expected[t][k];
            bool ok;
            if (want == 'o') ok = g.on() && !g.r.refused && g.counted == 0;
            else {
                const BusJsonRead why = want == 'B' ? BusJsonRead::BadEscape : want == 'U' ? BusJsonRead::Unterminated : BusJsonRead::BadText;
                ok = !g.on() && g.r.refused && g.counted == 1 && g.r.field == BusHeadField::Src && g.r.why == why;
            }
            if (!ok) printf("  src edge: %zu bytes then %s: wanted '%c', got go=%d refused=%d why=%d\n", sizes[k], tails[t].what, want, (int)g.r.go, (int)g.r.refused, (int)g.r.why);
            CHECK(ok);
        }
    }
    /* a src that went on past the room is another sender's, with an empty src: the own id is not it, even when it begins the text */
    Rig g;
    g.send(kTopic, "{\"ns\":\"x/y\",\"type\":\"state\",\"val\":7,\"src\":\"cyd-01" + std::string(48, 's') + "\"}");
    CHECK(g.on() && g.counted == 0);
}

static void step_the_topic_scope() {
    char out[kBusHeadScopeCap];
    CHECK(bus_head_topic_scope("composeio/global/x", 18, out, sizeof out) && !strcmp(out, "global"));
    CHECK(bus_head_topic_scope("a/b/", 4, out, sizeof out) && !strcmp(out, "b"));
    CHECK(!bus_head_topic_scope("a//b", 4, out, sizeof out));                       /* an empty scope is none */
    CHECK(!bus_head_topic_scope("a/b", 3, out, sizeof out) && !bus_head_topic_scope("ab", 2, out, sizeof out));
    CHECK(!bus_head_topic_scope("", 0, out, sizeof out) && !bus_head_topic_scope(nullptr, 5, out, sizeof out));
    CHECK(!bus_head_topic_scope("a/b/c", -1, out, sizeof out));
    CHECK(bus_head_topic_scope("a/b/c", 4, out, sizeof out) && !strcmp(out, "b"));    /* only 4 bytes are the topic: "a/b/" */
    CHECK(!bus_head_topic_scope("a/b/c", 3, out, sizeof out));                         /* "a/b": no second slash */
    CHECK(bus_head_topic_scope("p/12345678901234567890/n", 24, out, sizeof out) && !strcmp(out, "12345678901"));  /* cut to the room */
    std::string far(130, 'p'); far += "/s/n";                                       /* the slashes are beyond the first 127 bytes */
    CHECK(!bus_head_topic_scope(far.c_str(), (int)far.size(), out, sizeof out));
    CHECK(!bus_head_topic_scope("a\0/b/c", 6, out, sizeof out));                    /* a NUL ends what is looked at */
}

static void step_a_val_text_that_does_not_end_is_counted() {
    CHECK(bus_val_counts(BusJsonRead::Unterminated));
    CHECK(bus_val_counts(BusJsonRead::TooLong) && bus_val_counts(BusJsonRead::BadEscape) && bus_val_counts(BusJsonRead::BadText));
    CHECK(!bus_val_counts(BusJsonRead::Ok) && !bus_val_counts(BusJsonRead::NotString));
}

static void step_finds_a_field_and_skips_string_literals() {
    const char* m = "{\"a\":\"{\\\"src\\\":1}\",\"src\":\"x\", \"type\" :\t\"state\"}";
    const char* p = bus_json_value(m, "src");
    CHECK(p && !strncmp(p, "\"x\"", 3));
    p = bus_json_value(m, "type");
    CHECK(p && !strncmp(p, "\"state\"", 7));
    CHECK(!bus_json_value(m, "scope") && !bus_json_value("", "src"));
}

/* A KNOWN LIMIT, pinned as it is today, not a wish: the scanner does not track braces, so the first match wins at any
 * depth and a key inside a nested object is found.  A message that has its own src and type before val is read right. */
static void step_first_match_wins_at_any_depth() {
    const char* nested = "{\"ns\":\"x/y\",\"val\":{\"type\":\"event\",\"src\":\"cyd-01\"}}";
    const char* p = bus_json_value(nested, "src");
    CHECK(p && !strncmp(p, "\"cyd-01\"", 8));
    p = bus_json_value(nested, "type");
    CHECK(p && !strncmp(p, "\"event\"", 7));
    const char* own = "{\"src\":\"a\",\"type\":\"state\",\"val\":{\"type\":\"event\",\"src\":\"b\"}}";
    p = bus_json_value(own, "src");
    CHECK(p && !strncmp(p, "\"a\"", 3));
    p = bus_json_value(own, "type");
    CHECK(p && !strncmp(p, "\"state\"", 7));
}

int main() {
    reader_buffer();
    type_field();
    src_field();
    scope_field();
    own_id_fits();
    step_defaults_and_plain_messages();
    step_counts_every_refusal_once();
    step_says_when_a_line_is_due();
    step_own_echo_and_confirm();
    step_src_over_the_room();
    step_src_at_the_edge_of_the_room();
    step_the_topic_scope();
    step_a_val_text_that_does_not_end_is_counted();
    step_finds_a_field_and_skips_string_literals();
    step_first_match_wins_at_any_depth();
    printf("native_bus_head: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
