/*
 * bus_mqtt_read_selftest.cpp -- one incoming MQTT message, from its payload to the event (env native_bus_read).
 *
 * bus_mqtt_read (bus_mqtt_read.h) is the one step handle_data calls: the head (bus_head_decide), then the name
 * (bus_ns_resolve), then the value.  It is run here whole, against a real BusTextRefusals, for two sizes of event:
 * what is dropped, what is counted (each refused message once and nothing else), which field and why, when a line is
 * due, and what the event holds when the message goes on.  The event sits in front of guard bytes: none of them may
 * change, whatever the message.  A stream of generated messages (bus_mqtt_read_stream.h) is run through it last and
 * its outcomes are hashed, a hash for each class of message, against numbers made by the code this step came out of.
 *
 *   pio run -e native_bus_read && .pio/build/native_bus_read/program      Exit 0 = every check passed.
 */
#include "bus_mqtt_read.h"
#include "bus_mqtt_read_stream.h"

#include <cmath>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>
#include <cstdint>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static std::string q(const std::string& body) { return "\"" + body + "\""; }

template <int STR>
struct Rig {
    struct Frame { BusEventT<STR> ev; unsigned char guard[64]; };
    Frame* f;
    BusTextRefusals refused;
    int64_t now = 1000000;
    const char* own = "cyd-01";
    const char* confirm = "";
    BusReadResult r;
    long counted = 0;
    Rig() : f(new Frame) { memset(f, 0, sizeof(Frame)); memset(f->guard, 0xA7, sizeof f->guard); r.go = BusHeadGo::GoOn; }
    ~Rig() { delete f; }
    BusEventT<STR>& ev() { return f->ev; }
    bool guard_ok() const { for (unsigned char c : f->guard) if (c != 0xA7) return false; return true; }
    void send(const std::string& topic, const std::string& payload, bool quiet_gap = false) {
        if (!quiet_gap) now += 20 * 1000000LL;
        const uint32_t before = refused.total;
        const BusHeadIn in = { payload.c_str(), topic.c_str(), (int)topic.size(), own, confirm };
        bus_mqtt_read<STR>(in, refused, now, f->ev, r);
        counted = (long)(refused.total - before);
        if (!guard_ok()) { printf("  guard bytes changed by: %s\n", payload.c_str()); }
        CHECK(guard_ok());
    }
    bool on() const { return r.go == BusHeadGo::GoOn; }
    /* dropped, counted once; field, reason, and a line due */
    bool refused_as(BusHeadField fld, BusJsonRead why) const {
        return !on() && r.refused && counted == 1 && r.log_due && r.field == fld && r.why == why;
    }
    bool name_refused_as(BusNsFrom why) const {
        return !on() && r.refused && counted == 1 && r.log_due && r.field == BusHeadField::Ns && r.ns_why == why;
    }
    bool dropped_quietly() const { return !on() && !r.refused && !r.log_due && counted == 0; }
    bool went_on() const { return on() && !r.refused && !r.log_due && counted == 0; }
};

static const std::string kTopic = "composeio/global/x/y";       /* a topic with a scope and the name x/y */
static const std::string kNoScope = "x/y";                      /* a topic with no scope: the payload's is read */
static std::string msg(const std::string& val, const std::string& src = "\"other\"", const std::string& type = "\"state\"",
                       const std::string& scope = "", const std::string& ns = "\"x/y\"") {
    std::string m = "{";
    if (!ns.empty()) m += "\"ns\":" + ns + ",";
    if (!src.empty()) m += "\"src\":" + src + ",";
    if (!type.empty()) m += "\"type\":" + type + ",";
    if (!scope.empty()) m += "\"scope\":" + scope + ",";
    if (!val.empty()) m += "\"val\":" + val;
    else m += "\"seq\":1";
    return m + "}";
}

/* ---- what the event holds when a message goes on ---- */
template <int STR> static void plain_values() {
    typedef typename BusEventT<STR>::Kind Kind;
    Rig<STR> g;
    memset(&g.ev(), 0x5A, sizeof(g.ev()));        /* junk in the event: the step begins with a clean slate */
    g.send(kTopic, msg("\"hello\""));
    CHECK(g.went_on() && g.ev().kind == Kind::String && !strcmp(g.ev().str, "hello") && !strcmp(g.ev().ns, "x/y"));
    CHECK(!strcmp(g.ev().scope, "global") && g.ev().type == BusMessageType::State && !g.ev().unknown && g.ev().b == false && g.ev().num == 0);
    g.send(kTopic, msg("true"));
    CHECK(g.went_on() && g.ev().kind == Kind::Bool && g.ev().b && g.ev().str[0] == 0);
    g.send(kTopic, msg("false"));
    CHECK(g.went_on() && g.ev().kind == Kind::Bool && !g.ev().b);
    g.send(kTopic, msg("42"));
    CHECK(g.went_on() && g.ev().kind == Kind::Number && g.ev().num == 42 && g.ev().str[0] == 0);
    g.send(kTopic, msg("-3.5e2"));
    CHECK(g.went_on() && g.ev().kind == Kind::Number && g.ev().num == -350);
    g.send(kTopic, msg("\"\""));
    CHECK(g.went_on() && g.ev().kind == Kind::String && g.ev().str[0] == 0);
    /* the heartbeat keeps its type and the scope of the topic */
    g.send("composeio/local/x/y", msg("1", "\"other\"", "\"heartbeat\""));
    CHECK(g.went_on() && g.ev().type == BusMessageType::Heartbeat && !strcmp(g.ev().scope, "local"));
    /* the scope of the payload when the topic has none */
    g.send(kNoScope, msg("1", "\"other\"", "\"state\"", "\"remote\""));
    CHECK(g.went_on() && !strcmp(g.ev().scope, "remote"));
    g.send(kNoScope, msg("1"));
    CHECK(g.went_on() && g.ev().scope[0] == 0);
    CHECK(g.refused.total == 0);
}

/* numbers and words that begin like a value: as strtod and strncmp read them, as the chip always did */
template <int STR> static void odd_values() {
    typedef typename BusEventT<STR>::Kind Kind;
    Rig<STR> g;
    g.send(kTopic, msg("trueish"));      CHECK(g.went_on() && g.ev().kind == Kind::Bool && g.ev().b);
    g.send(kTopic, msg("falsey"));       CHECK(g.went_on() && g.ev().kind == Kind::Bool && !g.ev().b);
    g.send(kTopic, msg("nullx"));        CHECK(g.went_on() && g.ev().kind == Kind::Null);
    g.send(kTopic, msg("nul"));          CHECK(g.dropped_quietly());                  /* strtod finds no digits */
    g.send(kTopic, msg("-"));            CHECK(g.dropped_quietly());
    g.send(kTopic, msg("abc"));          CHECK(g.dropped_quietly());
    g.send(kTopic, msg("1.5abc"));       CHECK(g.went_on() && g.ev().kind == Kind::Number && g.ev().num == 1.5);
    g.send(kTopic, msg("0x1p3"));        CHECK(g.went_on() && g.ev().kind == Kind::Number && g.ev().num == 8);
    g.send(kTopic, msg("1e400"));        CHECK(g.went_on() && g.ev().kind == Kind::Number && std::isinf(g.ev().num));
    g.send(kTopic, msg("nan"));          CHECK(g.went_on() && g.ev().kind == Kind::Number && std::isnan(g.ev().num));
    g.send(kTopic, msg("inf"));          CHECK(g.went_on() && g.ev().kind == Kind::Number && std::isinf(g.ev().num));
    g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"val\":  \t5}");     /* spaces and tabs after the colon are skipped */
    CHECK(g.went_on() && g.ev().num == 5);
    g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"val\":");            /* val is the last thing in the payload */
    CHECK(g.dropped_quietly());
    CHECK(g.refused.total == 0);
}

/* ---- a missing val, a missing name ---- */
template <int STR> static void missing_parts() {
    Rig<STR> g;
    g.send(kTopic, msg(""));                                         CHECK(g.dropped_quietly());   /* no val */
    g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"type\":\"state\",\"value\":5}");  CHECK(g.dropped_quietly());
    g.send("composeio/global", msg("5", "\"other\"", "\"state\"", "", ""));    CHECK(g.dropped_quietly());   /* no name anywhere */
    g.send("", msg("5", "\"other\"", "\"state\"", "", ""));          CHECK(g.dropped_quietly());
    g.send(kTopic, msg("5", "\"other\"", "\"state\"", "", ""));      CHECK(g.went_on() && !strcmp(g.ev().ns, "x/y"));   /* the topic's name */
    g.send(kTopic, msg("5", "\"other\"", "\"state\"", "", "\"\"")); CHECK(g.went_on() && !strcmp(g.ev().ns, "x/y"));   /* an empty ns: the topic */
    g.send(kTopic, msg("5", "\"other\"", "\"state\"", "", "12"));    CHECK(g.went_on() && !strcmp(g.ev().ns, "x/y"));   /* ns not a string */
    g.send(kTopic, msg("5", "\"other\"", "\"state\"", "", "\"a/b\"")); CHECK(g.went_on() && !strcmp(g.ev().ns, "a/b"));  /* the payload's wins */
    CHECK(g.refused.total == 0);
}

/* ---- null: a state of nothing set; for any other kind of message it means nothing ---- */
template <int STR> static void null_values() {
    typedef typename BusEventT<STR>::Kind Kind;
    Rig<STR> g;
    g.send(kTopic, msg("null"));
    CHECK(g.went_on() && g.ev().kind == Kind::Null && g.ev().type == BusMessageType::State && g.ev().num == 0 && g.ev().str[0] == 0);
    g.send(kTopic, msg("null", "\"other\"", "\"heartbeat\""));
    CHECK(g.dropped_quietly());
    CHECK(g.refused.total == 0);
}

/* ---- every refusal of every one of the five fields: dropped, counted once, field and reason, a line due ---- */
struct Bad { const char* what; std::string lit; BusJsonRead why; BusNsFrom ns_why; };
static std::vector<Bad> bads() {
    return {
        { "unknown escape",     "\"st\\q\"",                BusJsonRead::BadEscape,    BusNsFrom::Unreadable },
        { "short \\u",          "\"stat\\u00\"",            BusJsonRead::BadEscape,    BusNsFrom::Unreadable },
        { "\\u0000",            "\"heartbeat\\u0000junk\"", BusJsonRead::BadEscape,    BusNsFrom::Unreadable },
        { "lone surrogate",     "\"ab\\ud800\"",            BusJsonRead::BadEscape,    BusNsFrom::Unreadable },
        { "not UTF-8",          std::string("\"st\xff") + "\"", BusJsonRead::BadText,  BusNsFrom::Unreadable },
        { "backslash then comma", "\"state\\",              BusJsonRead::BadEscape,    BusNsFrom::Unreadable },
    };
}
template <int STR> static void every_field_refused_once() {
    for (const Bad& b : bads()) {
        Rig<STR> g;
        g.send(kTopic, msg("7", "\"other\"", b.lit));                     /* type */
        CHECK(g.refused_as(BusHeadField::Type, b.why));
        g.send(kTopic, msg("7", b.lit));                                  /* src */
        CHECK(g.refused_as(BusHeadField::Src, b.why));
        g.send(kNoScope, msg("7", "\"other\"", "\"state\"", b.lit));       /* scope, the topic has none */
        CHECK(g.refused_as(BusHeadField::Scope, b.why));
        g.send(kTopic, msg("7", "\"other\"", "\"state\"", "", b.lit));     /* ns */
        CHECK(g.name_refused_as(b.ns_why));
        g.send(kTopic, msg(b.lit));                                       /* val */
        CHECK(g.refused_as(BusHeadField::Val, b.why));
        CHECK(g.refused.total == 5);
    }
    /* the rooms: one byte over is refused, never cut */
    { Rig<STR> g; g.send(kTopic, msg("7", "\"other\"", q(std::string(24, 't'))));  CHECK(g.refused_as(BusHeadField::Type, BusJsonRead::TooLong)); }
    { Rig<STR> g; g.send(kNoScope, msg("7", "\"other\"", "\"state\"", q(std::string(12, 's')))); CHECK(g.refused_as(BusHeadField::Scope, BusJsonRead::TooLong)); }
    { Rig<STR> g; g.send(kTopic, msg("7", "\"other\"", "\"state\"", "", q(std::string(96, 'n')))); CHECK(g.name_refused_as(BusNsFrom::TooLong)); }
    { Rig<STR> g; g.send("composeio/global/" + std::string(96, 'n'), msg("7", "\"other\"", "\"state\"", "", "")); CHECK(g.name_refused_as(BusNsFrom::TooLong)); }
    { Rig<STR> g; g.send("composeio/global/n\xff", msg("7", "\"other\"", "\"state\"", "", "")); CHECK(g.name_refused_as(BusNsFrom::Unreadable)); }
    { Rig<STR> g; g.send(kTopic, msg(q(std::string(STR, 'v')))); CHECK(g.refused_as(BusHeadField::Val, BusJsonRead::TooLong)); }
    /* a val with no closing quote is a refused text and counted: the end of the payload comes before the quote */
    { Rig<STR> g; g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"type\":\"state\",\"val\":\"abc"); CHECK(g.refused_as(BusHeadField::Val, BusJsonRead::Unterminated)); }
    /* a name with no closing quote is refused, and the topic is not tried instead */
    { Rig<STR> g; g.send(kTopic, "{\"src\":\"other\",\"type\":\"state\",\"val\":7,\"ns\":\"abc"); CHECK(g.name_refused_as(BusNsFrom::Unreadable)); }
    /* a src over the room only goes on (bus_head_selftest holds its edge) */
    { Rig<STR> g; g.send(kTopic, msg("7", q(std::string(60, 's')))); CHECK(g.went_on() && g.refused.total == 0); }
}

/* ---- the exact room of the event's text, one more is refused ---- */
template <int STR> static void room_of_the_text() {
    typedef typename BusEventT<STR>::Kind Kind;
    { Rig<STR> g; g.send(kTopic, msg(q(std::string(STR - 1, 'v'))));
      CHECK(g.went_on() && g.ev().kind == Kind::String && strlen(g.ev().str) == (size_t)STR - 1); }
    { Rig<STR> g; g.send(kTopic, msg(q(std::string(STR, 'v')))); CHECK(g.refused_as(BusHeadField::Val, BusJsonRead::TooLong)); }
    { Rig<STR> g; g.send(kTopic, msg(q(std::string(STR - 2, 'v') + "\\n")));            /* an escape: one byte of text */
      CHECK(g.went_on() && strlen(g.ev().str) == (size_t)STR - 1); }
    { Rig<STR> g; g.send(kTopic, msg(q(std::string(STR - 2, 'v') + "\\u00e9")));         /* two bytes: one too many */
      CHECK(g.refused_as(BusHeadField::Val, BusJsonRead::TooLong)); }
    /* a structured value: the balanced text, verbatim, in STR - 1 bytes; one more is refused */
    { std::string inner(STR - 1 - 4, 'a');
      Rig<STR> g; g.send(kTopic, msg("[\"" + inner + "\"]"));                            /* [ " inner " ] = STR - 1 bytes */
      CHECK(g.went_on() && g.ev().kind == Kind::String && strlen(g.ev().str) == (size_t)STR - 1 && g.ev().str[0] == '['); }
    { std::string inner(STR - 4, 'a');
      Rig<STR> g; g.send(kTopic, msg("[\"" + inner + "\"]")); CHECK(g.refused_as(BusHeadField::Val, BusJsonRead::TooLong)); }
    /* brackets inside a literal do not count; the span is verbatim */
    { Rig<STR> g; g.send(kTopic, msg("{\"a\":\"]}\",\"b\":[1,[2]]}"));
      CHECK(g.went_on() && !strcmp(g.ev().str, "{\"a\":\"]}\",\"b\":[1,[2]]}")); }
    /* a structured value whose brackets never close: dropped and NOT counted (it is not a text) */
    { Rig<STR> g;
      g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"type\":\"state\",\"val\":[1,2");     CHECK(g.dropped_quietly());
      g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"type\":\"state\",\"val\":{\"a\":1");  CHECK(g.dropped_quietly());
      g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"type\":\"state\",\"val\":[\"]\"");    CHECK(g.dropped_quietly());
      CHECK(g.refused.total == 0 && !g.refused.logged); }
}

/* A KNOWN LIMIT, pinned as it is today, not a wish: the span of a structured value counts brackets without matching
 * their kinds, so "[1}" is a balanced span and goes on as the text "[1}". */
template <int STR> static void mismatched_brackets_are_a_span() {
    typedef typename BusEventT<STR>::Kind Kind;
    Rig<STR> g;
    g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"val\":[1}");
    CHECK(g.went_on() && g.ev().kind == Kind::String && !strcmp(g.ev().str, "[1}"));
}

/* ---- two faults in one message: counted once, and the first in the order of the step is the one named ---- */
template <int STR> static void two_faults_once() {
    { Rig<STR> g; g.send(kNoScope, msg("\"v\\q\"", "\"a\\q\"", "\"b\\q\"", "\"c\\q\"", "\"n\\q\""));
      CHECK(g.refused_as(BusHeadField::Src, BusJsonRead::BadEscape) && g.refused.total == 1); }
    { Rig<STR> g; g.send(kNoScope, msg("\"v\\q\"", "\"other\"", "\"b\\q\"", "\"c\\q\"", "\"n\\q\""));
      CHECK(g.refused_as(BusHeadField::Type, BusJsonRead::BadEscape) && g.refused.total == 1); }
    { Rig<STR> g; g.send(kNoScope, msg("\"v\\q\"", "\"other\"", "\"state\"", "\"c\\q\"", "\"n\\q\""));
      CHECK(g.refused_as(BusHeadField::Scope, BusJsonRead::BadEscape) && g.refused.total == 1); }
    { Rig<STR> g; g.send(kTopic, msg("\"v\\q\"", "\"other\"", "\"state\"", "\"c\\q\"", "\"n\\q\""));        /* the topic has a scope: not read */
      CHECK(g.name_refused_as(BusNsFrom::Unreadable) && g.refused.total == 1); }
    { Rig<STR> g; g.send(kTopic, msg("\"v\\q\"", "\"other\"", "\"state\"", "", "\"n\\q\""));
      CHECK(g.name_refused_as(BusNsFrom::Unreadable) && g.refused.total == 1); }
    { Rig<STR> g; g.send(kTopic, msg(q(std::string(STR, 'v')), "\"other\"", "\"state\"", "", q(std::string(96, 'n'))));
      CHECK(g.name_refused_as(BusNsFrom::TooLong) && g.refused.total == 1); }
    { Rig<STR> g; g.send(kTopic, msg("[1,2", "\"other\"", "\"state\"", "", "\"n\\q\""));
      CHECK(g.name_refused_as(BusNsFrom::Unreadable) && g.refused.total == 1); }
}

/* ---- the own echo, and the confirm name ---- */
template <int STR> static void own_echo_and_confirm() {
    typedef typename BusEventT<STR>::Kind Kind;
    { Rig<STR> g;
      g.send(kTopic, msg("7", "\"cyd-01\""));                                   CHECK(g.dropped_quietly());
      /* an own echo that carries a refused text of any other field is not counted either */
      g.send(kTopic, msg("7", "\"cyd-01\"", "\"st\\q\""));                      CHECK(g.dropped_quietly());
      g.send(kNoScope, msg("7", "\"cyd-01\"", "\"state\"", "\"s\\q\""));       CHECK(g.dropped_quietly());
      g.send(kTopic, msg("7", "\"cyd-01\"", "\"state\"", "", "\"n\\q\""));      CHECK(g.dropped_quietly());
      g.send(kTopic, msg("\"v\\q\"", "\"cyd-01\""));                            CHECK(g.dropped_quietly());
      g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"cyd-01\",\"type\":\"state\",\"val\":\"abc"); CHECK(g.dropped_quietly());
      /* the own id and a bad escape is a refused src: counted */
      g.send(kTopic, msg("7", "\"cyd-01\\q\""));                                CHECK(g.refused_as(BusHeadField::Src, BusJsonRead::BadEscape));
      CHECK(g.refused.total == 1); }
    { Rig<STR> g; g.confirm = "_device/cyd-01/confirm";
      const std::string cn = "\"_device/cyd-01/confirm\"";
      g.send(kTopic, msg("\"5\"", "\"cyd-01\"", "\"state\"", "", cn));            CHECK(g.went_on() && g.ev().kind == Kind::String && !strcmp(g.ev().str, "5"));
      g.send("composeio/global/_device/cyd-01/confirm", msg("\"5\"", "\"cyd-01\"", "\"state\"", "", ""));   CHECK(g.went_on());
      g.send(kTopic, msg("\"5\"", "\"cyd-01\""));                                CHECK(g.dropped_quietly());   /* another name: still an echo */
      /* on the confirm name the echo goes on and is read like any other message: a refused val is counted */
      g.send(kTopic, msg("\"v\\q\"", "\"cyd-01\"", "\"state\"", "", cn));        CHECK(g.refused_as(BusHeadField::Val, BusJsonRead::BadEscape));
      g.send(kTopic, msg("\"5\"", "\"cyd-01\"", "\"st\\q\"", "", cn));           CHECK(g.refused_as(BusHeadField::Type, BusJsonRead::BadEscape));
      g.send(kTopic, "{\"ns\":\"_device/cyd-01/confirm\",\"src\":\"cyd-01\",\"type\":\"state\",\"val\":\"5");  CHECK(g.refused_as(BusHeadField::Val, BusJsonRead::Unterminated));
      /* an echo with a refused name is not on the confirm name */
      g.send(kTopic, msg("7", "\"cyd-01\"", "\"state\"", "", "\"n\\q\""));       CHECK(g.dropped_quietly()); }
}

/* ---- the 10 s rule: the first refusal has a line, then one in 10 s; every refusal is counted ---- */
template <int STR> static void the_ten_second_rule() {
    Rig<STR> g;
    g.send(kTopic, msg("\"v\\q\""));                    CHECK(g.r.refused && g.r.log_due && g.refused.total == 1);
    g.send(kTopic, msg("\"v\\q\""), true);              CHECK(g.r.refused && !g.r.log_due && g.refused.total == 2);
    g.send(kTopic, msg("7", "\"a\\q\""), true);         CHECK(g.r.refused && !g.r.log_due && g.refused.total == 3);
    g.now += kBusRefusalLogIntervalUs - 1;                /* one microsecond short of 10 s after the line */
    g.send(kTopic, msg("7", "\"other\"", "\"state\"", "", "\"n\\q\""), true);
    CHECK(g.r.refused && !g.r.log_due && g.refused.total == 4);
    g.now += 1;                                            /* exactly 10 s */
    g.send(kTopic, msg("\"v\\q\""), true);
    CHECK(g.r.refused && g.r.log_due && g.refused.total == 5);
    g.send(kTopic, "{\"ns\":\"x/y\",\"src\":\"other\",\"val\":[1", true);   CHECK(g.dropped_quietly());
    g.send(kTopic, msg("7"), true);                      CHECK(g.went_on() && g.refused.total == 5);
}

/* ---- a message dropped at the head leaves the event as it was; one that goes on is whole ---- */
template <int STR> static void the_event_is_written_only_when_it_goes_on() {
    Rig<STR> g;
    memset(&g.ev(), 0x5A, sizeof(g.ev()));
    unsigned char before[sizeof(g.ev())]; memcpy(before, &g.ev(), sizeof before);
    g.send(kTopic, msg("7", "\"cyd-01\""));
    CHECK(!g.on() && !memcmp(before, &g.ev(), sizeof before));
    g.send(kTopic, msg("7", "\"other\"", "\"bogus\""));
    CHECK(!g.on() && !memcmp(before, &g.ev(), sizeof before));
    g.send(kTopic, msg("7", "\"o\\q\""));
    CHECK(!g.on() && !memcmp(before, &g.ev(), sizeof before));
}

template <int STR> static void suite() {
    plain_values<STR>();
    odd_values<STR>();
    missing_parts<STR>();
    null_values<STR>();
    every_field_refused_once<STR>();
    room_of_the_text<STR>();
    mismatched_brackets_are_a_span<STR>();
    two_faults_once<STR>();
    own_echo_and_confirm<STR>();
    the_ten_second_rule<STR>();
    the_event_is_written_only_when_it_goes_on<STR>();
}

/* ---- the stream of generated messages (bus_mqtt_read_stream.h), against numbers made by the chip's code before this step existed ----
 * One hash for each class of message, so that a red check says which class changed.  The numbers were made by the
 * chip's own handle_data of commit 80a2968 (the function this step came out of), run on the host with the same stream
 * and the same text of outcome; they are not made by this code.  Changing one is a decision about the behaviour of the
 * board.  THE EXCEPTION, decided with the change that made the field finder read the top level only (bus_json_value):
 * classes 0 and 1 (well-formed messages, and each of them cut at every length) keep the numbers of that commit, so the
 * finder answers on them as the first-match reader did.  Classes 2, 3 and 4 hold other numbers since that change, and only
 * for the messages the new finder reads differently, which are of three kinds: a key inside a value (the class 3 messages
 * with a nested message in the value, and the one val of the stream that holds a src and a type), a key that stands twice
 * (the same word, the last one is read now), and a text that is not JSON (a string left open or a bracket put in by the
 * one-byte change, where the old reader and this one read the broken text each in its own way).  bus_head_selftest
 * (same_answers_as_main_without_nested_keys) and python/scripts/bus_head_fuzz.py hold the finder against the old reader
 * on messages with none of these.  The sink does what handle_data does around the step: it drops a payload that does not fit the payload buffer
 * (BUS_PAYLOAD_CAP: 512, and 2048 on the Qualia) and ends the text at its first NUL. */
template <int STR>
struct StreamSink {
    BusTextRefusals refused;
    BusEventT<STR>* ev = new BusEventT<STR>;
    uint64_t h[kStreamClasses];
    long n[kStreamClasses] = {0}, posted[kStreamClasses] = {0};
    int cls = 0;
    size_t payload_cap;
    explicit StreamSink(size_t cap) : payload_cap(cap) { for (auto& x : h) x = kStreamHashStart; }
    ~StreamSink() { delete ev; }
    void begin(int c) { cls = c; }
    void message(const std::string& topic, const std::string& payload, const char* own, const char* confirm, int64_t now) {
        n[cls]++;
        if (payload.size() >= payload_cap) { h[cls] = stream_outcome<STR>(h[cls], false, 0, 0, nullptr); return; }
        const std::string p(payload.c_str());                 /* the text ends at its first NUL */
        const uint32_t before = refused.total;
        const BusHeadIn in = { p.c_str(), topic.c_str(), (int)topic.size(), own, confirm };
        BusReadResult r;
        bus_mqtt_read<STR>(in, refused, now, *ev, r);
        const bool on = r.go == BusHeadGo::GoOn;
        if (on) posted[cls]++;
        h[cls] = stream_outcome<STR>(h[cls], on, (unsigned)(refused.total - before), (r.refused && r.log_due) ? 1 : 0, on ? ev : nullptr);
    }
};
template <int STR>
static void stream_against_the_record(size_t payload_cap, const uint64_t (&want)[kStreamClasses], const long (&count)[kStreamClasses]) {
    StreamSink<STR> sink(payload_cap);
    stream_run<STR>(sink);
    for (int c = 0; c < kStreamClasses; c++) {
        const bool ok = sink.h[c] == want[c] && sink.n[c] == count[c] && sink.posted[c] > 0;
        if (!ok) printf("  stream class %d (STR %d): %ld messages, %ld go on, hash 0x%016llxULL (record 0x%016llxULL, %ld)\n", c, STR, sink.n[c], sink.posted[c], (unsigned long long)sink.h[c], (unsigned long long)want[c], count[c]);
        CHECK(ok);
    }
}
static void stream_of_generated_messages() {
    /* classes: 0 well-formed, 1 cut at every length, 2 one byte changed, 3 field missing, doubled, nested, 4 long texts around the rooms */
    static const uint64_t small[kStreamClasses] = { 0x68d2fd532ac10d18ULL, 0x4ffe9e847f58bd4eULL, 0xe351bd99dbb2afc0ULL, 0xd03460c6f30027cfULL, 0xa7e31d3b53abbd2aULL };
    static const long small_n[kStreamClasses] = { 3000, 4695, 3600, 3000, 2500 };
    static const uint64_t big[kStreamClasses] = { 0x2ae9b81bac2306beULL, 0xad18f8703216cbe1ULL, 0xb6f29b8f97e0519dULL, 0x23ee32365b5c3a05ULL, 0x2b0191d3c6ee9448ULL };
    static const long big_n[kStreamClasses] = { 3000, 6103, 3600, 3000, 2500 };
    stream_against_the_record<96>(512, small, small_n);
    stream_against_the_record<1026>(2048, big, big_n);
}

int main() {
    suite<96>();       /* the size of the boards with the default text room */
    suite<1026>();     /* the size of the Qualia board (CXC_BUS_EVENT_STR_CAP_MQTT) */
    stream_of_generated_messages();
    printf("native_bus_read: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
