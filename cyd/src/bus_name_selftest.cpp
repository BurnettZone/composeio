/*
 * bus_name_selftest.cpp -- a name is kept whole in 96 bytes or refused, never cut (env native_bus_name).
 *
 *   pio run -e native_bus_name && .pio/build/native_bus_name/program      Exit 0 = every check passed.
 */
#include "bus_name.h"
#include "bus_text_refusal.h"

#include <cstdio>
#include <cstring>
#include <string>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static BusNsFrom resolve(const std::string& payload_ns_value, const std::string& topic, char* out, size_t cap = kBusNameBytes,
                         bool have_payload = true) {
    return bus_ns_resolve(have_payload ? payload_ns_value.c_str() : nullptr, topic.c_str(), (int)topic.size(), out, cap);
}
static std::string lit(const std::string& body) { return "\"" + body + "\""; }

int main() {
    char out[kBusNameBytes];
    const std::string n95(95, 'n'), n96(96, 'n'), n200(200, 'n');
    const std::string pre = "composeio/global/";

    /* the room: 95 bytes whole, 96 not */
    CHECK(kBusNameBytes == 96);
    CHECK(bus_name_whole("") && bus_name_whole("a") && bus_name_whole(n95.c_str()) && !bus_name_whole(n96.c_str()) && !bus_name_whole(n200.c_str()) && !bus_name_whole(nullptr));

    /* from the payload */
    CHECK(resolve(lit("dev/x"), pre + "other", out) == BusNsFrom::Payload && !strcmp(out, "dev/x"));
    CHECK(resolve(lit(n95), pre + "other", out) == BusNsFrom::Payload && n95 == out);
    CHECK(resolve(lit(n96), pre + "other", out) == BusNsFrom::TooLong && out[0] == 0);
    /* the name of the topic is not tried instead of a payload name that is too long: it is another name */
    CHECK(resolve(lit(n200), pre + "short", out) == BusNsFrom::TooLong && out[0] == 0);
    CHECK(resolve(lit(n96), "", out) == BusNsFrom::TooLong);
    /* an empty payload name, or one that is not a string literal at all: the topic is the name */
    CHECK(resolve(lit(""), pre + "from/topic", out) == BusNsFrom::Topic && !strcmp(out, "from/topic"));
    CHECK(resolve("12, \"x\":1", pre + "from/topic", out) == BusNsFrom::Topic && !strcmp(out, "from/topic"));
    CHECK(resolve("null", pre + "from/topic", out) == BusNsFrom::Topic && !strcmp(out, "from/topic"));
    CHECK(resolve("[1]", pre + "from/topic", out) == BusNsFrom::Topic && !strcmp(out, "from/topic"));
    /* a string literal with no closing quote is refused like any other refused name (it used to fall back to the
     * topic): the topic is not tried, whatever came before the end of the text */
    CHECK(resolve("\"never ends", pre + "from/topic", out) == BusNsFrom::Unreadable && out[0] == 0);
    CHECK(resolve("\"", pre + "from/topic", out) == BusNsFrom::Unreadable && out[0] == 0);
    CHECK(resolve("\"ends with a backslash\\", pre + "from/topic", out) == BusNsFrom::Unreadable && out[0] == 0);
    CHECK(resolve("\"never ends", "", out) == BusNsFrom::Unreadable);
    CHECK(resolve("\"" + n200, pre + "short", out) == BusNsFrom::TooLong);     /* too long wins over "does not end": it is read first */
    CHECK(resolve("", pre + "t", out, kBusNameBytes, false) == BusNsFrom::Topic && !strcmp(out, "t"));
    /* a payload name with an escape: read as JSON */
    CHECK(resolve(lit("a\\u0062c"), pre + "t", out) == BusNsFrom::Payload && !strcmp(out, "abc"));
    CHECK(resolve(lit("a\\u00zz"), pre + "t", out) == BusNsFrom::Unreadable && out[0] == 0);
    CHECK(resolve(lit("a\\x"), pre + "t", out) == BusNsFrom::Unreadable);
    CHECK(resolve(lit("a\\u0000b"), pre + "t", out) == BusNsFrom::Unreadable);
    CHECK(resolve(lit("a\xff"), pre + "t", out) == BusNsFrom::Unreadable);
    /* escapes count in bytes of the result: 95 bytes written as \u0061 six times over is a name of 95 */
    { std::string body; for (int i = 0; i < 95; i++) body += "\\u0061"; CHECK(resolve(lit(body), "", out) == BusNsFrom::Payload && std::string(95, 'a') == out); }
    { std::string body; for (int i = 0; i < 96; i++) body += "\\u0061"; CHECK(resolve(lit(body), "", out) == BusNsFrom::TooLong); }

    /* from the topic */
    CHECK(resolve("", pre + "a", out, kBusNameBytes, false) == BusNsFrom::Topic && !strcmp(out, "a"));
    CHECK(resolve("", pre + "a/b/c", out, kBusNameBytes, false) == BusNsFrom::Topic && !strcmp(out, "a/b/c"));      /* only two segments strip */
    CHECK(resolve("", pre + n95, out, kBusNameBytes, false) == BusNsFrom::Topic && n95 == out);
    CHECK(resolve("", pre + n96, out, kBusNameBytes, false) == BusNsFrom::TooLong && out[0] == 0);
    CHECK(resolve("", pre + n200, out, kBusNameBytes, false) == BusNsFrom::TooLong);
    CHECK(resolve("", "composeio/global", out, kBusNameBytes, false) == BusNsFrom::None);
    CHECK(resolve("", "composeio/global/", out, kBusNameBytes, false) == BusNsFrom::None);
    CHECK(resolve("", "composeio", out, kBusNameBytes, false) == BusNsFrom::None);
    CHECK(resolve("", "", out, kBusNameBytes, false) == BusNsFrom::None);
    CHECK(bus_ns_resolve(nullptr, nullptr, 0, out, sizeof out) == BusNsFrom::None);
    CHECK(bus_ns_resolve(nullptr, "composeio/global/abc", -1, out, sizeof out) == BusNsFrom::None);
    /* the topic is not terminated: only topic_len bytes are the name */
    CHECK(bus_ns_resolve(nullptr, "composeio/global/abcdef", 20, out, sizeof out) == BusNsFrom::Topic && !strcmp(out, "abc"));
    CHECK(resolve("", pre + "caf\xc3\xa9", out, kBusNameBytes, false) == BusNsFrom::Topic);
    CHECK(resolve("", pre + "bad\xff", out, kBusNameBytes, false) == BusNsFrom::Unreadable);
    /* a buffer smaller than the room: the same rule at its own size */
    { char small[8]; CHECK(resolve(lit("1234567"), "", small, sizeof small) == BusNsFrom::Payload && !strcmp(small, "1234567"));
      CHECK(resolve(lit("12345678"), "", small, sizeof small) == BusNsFrom::TooLong);
      CHECK(resolve("", pre + "1234567", small, sizeof small, false) == BusNsFrom::Topic);
      CHECK(resolve("", pre + "12345678", small, sizeof small, false) == BusNsFrom::TooLong); }

    /* THE POINT.  A name of 100 bytes whose first 95 are the name of something this board has: before, it was kept
     * cut and delivered as that other name.  Now it is refused on every way in. */
    {
        const std::string mine = std::string(95, 'q');
        const std::string long_one = mine + "tail!";
        CHECK(resolve(lit(long_one), pre + "x", out) == BusNsFrom::TooLong && std::string(out) != mine);
        CHECK(resolve("", pre + long_one, out, kBusNameBytes, false) == BusNsFrom::TooLong && std::string(out) != mine);
        CHECK(resolve(lit(mine), pre + "x", out) == BusNsFrom::Payload && mine == out);   /* the real one still comes in */
    }

    /* a refused name is counted with the other refusals and said by the one rule */
    {
        BusTextRefusals r;
        int said = 0;
        for (int i = 0; i < 40; i++) said += r.note(1000 + i * 1000) ? 1 : 0;
        CHECK(r.total == 40 && said == 1);
        CHECK(r.note(1000 + kBusRefusalLogIntervalUs) && r.total == 41);
    }
    printf("native_bus_name: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
