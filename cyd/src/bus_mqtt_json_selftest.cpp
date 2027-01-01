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
#include "json_text_corpus_generated.h"

#include <cmath>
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

/* ---- escaping, the other half of the rule: what goes in is valid JSON, and what is valid JSON comes out whole ---- */

static std::string read_back(const std::string& literal_body, BusJsonRead* why = nullptr) {
    char buf[1100];
    const std::string lit = "\"" + literal_body + "\"";
    const BusJsonRead r = bus_json_read(lit.c_str(), buf, sizeof buf);
    if (why) *why = r;
    return r == BusJsonRead::Ok ? std::string(buf) : std::string("<not read>");
}

static void json_text_corpus() {
    for (int i = 0; i < kJsonTextCaseCount; i++) {
        const JsonTextCase& c = kJsonTextCases[i];
        char payload[1100];
        const int n = bus_mqtt_state_text(payload, sizeof payload, kJsonCorpusNs, c.text, kJsonCorpusSrc, kJsonCorpusSeq);
        CHECK(n > 0 && (size_t)n == strlen(payload));
        if (!(n > 0 && std::string(payload) == c.message)) {
            printf("  case %d: board '%s'\n          Python '%s'\n", i, payload, c.message);
        }
        CHECK(n > 0 && std::string(payload) == c.message);          /* byte for byte what json.dumps writes */
        /* board to board: the value read out of the message is the text that went in */
        const char* val = strstr(payload, "\"val\":");
        CHECK(val != nullptr);
        if (val) {
            char buf[1100];
            CHECK(bus_json_read(val + 6, buf, sizeof buf) == BusJsonRead::Ok && std::string(buf) == c.text);
        }
        /* Python to board: both spellings Python writes give the text back */
        CHECK(read_back(c.escaped) == c.text);
        CHECK(read_back(c.ascii) == c.text);
        /* the name goes through the same escape */
        char nsmsg[1100];
        const int m = bus_mqtt_state_text(nsmsg, sizeof nsmsg, c.text, "x", kJsonCorpusSrc, 1);
        CHECK(m > 0 && strstr(nsmsg, (std::string("{\"ns\":\"") + c.escaped + "\",").c_str()) == nsmsg);
        const int k = bus_mqtt_state_text(nsmsg, sizeof nsmsg, "n", "x", c.text, 1);
        CHECK(k > 0 && strstr(nsmsg, (std::string("\"src\":\"") + c.escaped + "\",").c_str()) != nullptr);
    }
}

static void utf8_against_python() {
    for (int i = 0; i < kJsonRawCaseCount; i++) {
        const JsonRawCase& c = kJsonRawCases[i];
        CHECK(bus_utf8_valid(c.bytes, strlen(c.bytes)) == (c.valid != 0));
        char payload[256];
        const int n = bus_mqtt_state_text(payload, sizeof payload, "n", c.bytes, "s", 1);
        if (c.valid) CHECK(n > 0);
        else CHECK(n == kBusJsonInvalidText && !bus_fits(n, sizeof payload));
        const int t = bus_mqtt_state_text(payload, sizeof payload, c.bytes, "v", "s", 1);
        CHECK(c.valid ? t > 0 : t == kBusJsonInvalidText);           /* a name too */
        char topic[128];
        const int q = bus_mqtt_topic(topic, sizeof topic, "composeio", c.bytes);
        CHECK(c.valid ? q > 0 : q == kBusJsonInvalidText);
        BusJsonRead why;
        read_back(std::string(c.bytes), &why);                       /* raw bytes in a literal */
        CHECK(c.valid ? why == BusJsonRead::Ok : why == BusJsonRead::BadText);
    }
}

static void room_after_escaping() {
    const char* ns = "_device/cyd-display/status";
    const int fixed = fixed_part(ns);
    const size_t room = 255 - (size_t)fixed;
    /* every quote takes two bytes: room/2 quotes fit, one more does not; a control character takes six */
    for (const char* ch : {"\"", "\\", "\n", "\x01"}) {
        const size_t each = (ch[0] == '\x01') ? 6 : 2;
        const size_t fits = room / each;
        for (size_t count : {fits, fits + 1}) {
            std::string v;
            for (size_t k = 0; k < count; k++) v += ch;
            char payload[256];
            const int n = bus_mqtt_state_text(payload, sizeof payload, ns, v.c_str(), kSrc, 1);
            CHECK(n == fixed + (int)(count * each));                 /* the size after escaping */
            CHECK(bus_fits(n, sizeof payload) == (count == fits));
            const std::string head = std::string("{\"ns\":\"") + ns + "\",\"type\":\"state\",\"src\":\"" + kSrc + "\",\"scope\":\"global\",\"seq\":1,\"val\":\"";
            if (count == fits) CHECK(payload[n - 1] == '}' && read_back(std::string(payload + head.size(), count * each)) == v);
        }
    }
    /* the same text a valid reader takes back: the escaped form of every byte value that is a control character */
    for (int c = 1; c < 32; c++) {
        char one[2] = {(char)c, 0};
        char payload[256];
        CHECK(bus_mqtt_state_text(payload, sizeof payload, ns, one, kSrc, 1) > 0);
        const char* val = strstr(payload, "\"val\":");
        char buf[8];
        CHECK(val && bus_json_read(val + 6, buf, sizeof buf) == BusJsonRead::Ok && buf[0] == (char)c && buf[1] == 0);
    }
}

static void numbers_and_topics() {
    char payload[256];
    CHECK(bus_mqtt_state_number(payload, sizeof payload, "n", NAN, "s", 1) == kBusJsonNotFinite);
    CHECK(bus_mqtt_state_number(payload, sizeof payload, "n", INFINITY, "s", 1) == kBusJsonNotFinite);
    CHECK(bus_mqtt_state_number(payload, sizeof payload, "n", -INFINITY, "s", 1) == kBusJsonNotFinite);
    CHECK(!bus_fits(kBusJsonNotFinite, 256));
    CHECK(bus_mqtt_state_number(payload, sizeof payload, "n", -0.5, "s", 1) > 0 && strstr(payload, "\"val\":-0.5}"));
    CHECK(bus_mqtt_state_number(payload, sizeof payload, "n\"q", 3, "s", 1) > 0 && strstr(payload, "{\"ns\":\"n\\\"q\",") == payload);
    char topic[128];
    CHECK(bus_mqtt_topic(topic, sizeof topic, "composeio", "a/+/b") == kBusTopicWildcard && topic[0] == 0);
    CHECK(bus_mqtt_topic(topic, sizeof topic, "composeio", "a#") == kBusTopicWildcard);
    CHECK(bus_mqtt_topic(topic, sizeof topic, "composeio", "a\"b") > 0 && !strcmp(topic, "composeio/global/a\"b"));
    CHECK(bus_mqtt_topic(topic, sizeof topic, "composeio", "caf\xc3\xa9") > 0);
    /* the reason survives to the line: the sender is told which part, and why */
    int needed = 0; size_t rm = 0; bool say = false;
    BusTextRefusals r;
    CHECK(!bus_mqtt_send_ok(r, 1, kBusJsonInvalidText, 256, 10, 128, &needed, &rm, &say) && needed == kBusJsonInvalidText && say && r.total == 1);
    CHECK(!bus_mqtt_send_ok(r, 2, 10, 256, kBusTopicWildcard, 128, &needed, &rm, &say) && needed == kBusTopicWildcard && !say && r.total == 2);
}

static void reader_escapes() {
    struct { const char* body; const char* want; } ok[] = {
        {"\\u0041", "A"}, {"\\u00e9", "\xc3\xa9"}, {"\\u00E9", "\xc3\xa9"}, {"\\u20ac", "\xe2\x82\xac"},
        {"\\ud83d\\ude00", "\xf0\x9f\x98\x80"}, {"\\uD83D\\uDE00", "\xf0\x9f\x98\x80"},
        {"\\b", "\b"}, {"\\f", "\f"}, {"\\r", "\r"}, {"\\n", "\n"}, {"\\t", "\t"}, {"\\/", "/"},
        {"\\\"", "\""}, {"\\\\", "\\"}, {"\\u0001", "\x01"}, {"\\u001f", "\x1f"}, {"\\u007f", "\x7f"},
        {"a\\u0062c", "abc"}, {"", ""},
    };
    for (auto& c : ok) {
        BusJsonRead why;
        const std::string got = read_back(c.body, &why);
        if (got != c.want) printf("  reader: '%s' gave '%s' (%d)\n", c.body, got.c_str(), (int)why);
        CHECK(why == BusJsonRead::Ok && got == c.want);
    }
    const char* bad[] = {
        "\\u0000", "\\u00", "\\u00zz", "\\u", "\\ud83d", "\\ud83dx", "\\ud83d\\u0041", "\\ude00", "\\x41", "\\a", "\\0", "\\'",
        "\\ud83d\\ude0", "\\U0041", "\\ud83dxxdc00", "\\ud83d\\ue000", "\\ud83d\\udc00x\\u00",
    };
    for (const char* b : bad) {
        BusJsonRead why = BusJsonRead::Ok;
        read_back(b, &why);
        if (why != BusJsonRead::BadEscape && why != BusJsonRead::Unterminated) printf("  reader accepted '%s' (%d)\n", b, (int)why);
        CHECK(why == BusJsonRead::BadEscape || why == BusJsonRead::Unterminated);
    }
    /* \u0000 in particular: a C string cannot hold it, so it is refused, and never ends the text early */
    { BusJsonRead why; read_back("ab\\u0000cd", &why); CHECK(why == BusJsonRead::BadEscape); }
    /* bus_json_read_counted: the same reader, \u0000 is the byte 0 and the length is given; every other answer is the old reader's */
    {
        char buf[16];
        size_t n = 99;
        CHECK(bus_json_read_counted("\"ab\\u0000cd\"", buf, sizeof buf, &n) == BusJsonRead::Ok && n == 5 && !memcmp(buf, "ab\0cd", 6));
        CHECK(bus_json_read_counted("\"\\u0000\"", buf, sizeof buf, &n) == BusJsonRead::Ok && n == 1 && buf[0] == 0 && buf[1] == 0);
        CHECK(bus_json_read_counted("\"a\\u0000\"", buf, sizeof buf, &n) == BusJsonRead::Ok && n == 2);       /* "a" and "a\0" differ by length */
        CHECK(bus_json_read_counted("\"\"", buf, sizeof buf, &n) == BusJsonRead::Ok && n == 0);
        CHECK(bus_json_read_counted("\"\\u00e9\"", buf, sizeof buf, &n) == BusJsonRead::Ok && n == 2);
        char three[3];
        CHECK(bus_json_read_counted("\"a\\u0000\"", three, sizeof three, &n) == BusJsonRead::Ok && n == 2);    /* the room counts the NUL byte */
        CHECK(bus_json_read_counted("\"a\\u0000b\"", three, sizeof three, &n) == BusJsonRead::TooLong && n == 0 && three[0] == 0);
        CHECK(bus_json_read_counted("12", buf, sizeof buf, &n) == BusJsonRead::NotString && n == 0);
        /* a text the old reader refuses for another reason is refused the same way, the buffer empty and the length 0 */
        const char* refused[] = {"\"\\ud83d\"", "\"\\ude00\"", "\"\\u00zz\"", "\"\\x41\"", "\"abc", "\"abc\\", "\"\\u00\\u0000\"", "\"\\ud83d\\u0000\""};
        for (const char* r : refused) {
            char a[16], b[16];
            size_t m = 99;
            memset(a, 'x', sizeof a); memset(b, 'x', sizeof b);
            const BusJsonRead old_answer = bus_json_read(r, a, sizeof a);
            const BusJsonRead new_answer = bus_json_read_counted(r, b, sizeof b, &m);
            CHECK(old_answer == new_answer && new_answer != BusJsonRead::Ok && m == 0 && b[0] == 0 && a[0] == 0);
        }
        /* for a text with no \u0000 both readers give the same answer, bytes and length */
        const char* same[] = {"\"abc\"", "\"a\\u0042c\"", "\"\\u20ac\"", "\"\\ud83d\\ude00\"", "\"\\n\\t\\\\\\\"\\/\"", "\"\""};
        for (const char* s : same) {
            char a[16], b[16];
            size_t m = 99;
            CHECK(bus_json_read(s, a, sizeof a) == BusJsonRead::Ok && bus_json_read_counted(s, b, sizeof b, &m) == BusJsonRead::Ok && m == strlen(a) && !strcmp(a, b));
        }
    }
    /* a backslash that ends the input: the literal does not end */
    { char buf[16]; CHECK(bus_json_read("\"abc\\", buf, sizeof buf) == BusJsonRead::Unterminated); }
    /* the room is counted in bytes of the result: \u20ac is three */
    { char buf[3];  CHECK(bus_json_read("\"\\u20ac\"", buf, sizeof buf) == BusJsonRead::TooLong); }
    { char buf[4];  CHECK(bus_json_read("\"\\u20ac\"", buf, sizeof buf) == BusJsonRead::Ok && !strcmp(buf, "\xe2\x82\xac")); }
    { char buf[4];  CHECK(bus_json_read("\"\\ud83d\\ude00\"", buf, sizeof buf) == BusJsonRead::TooLong); }
    { char buf[5];  CHECK(bus_json_read("\"\\ud83d\\ude00\"", buf, sizeof buf) == BusJsonRead::Ok); }
    { char buf[3];  CHECK(bus_json_read("\"\\u0041\\u0042\"", buf, sizeof buf) == BusJsonRead::Ok && !strcmp(buf, "AB")); }
    { char buf[3];  CHECK(bus_json_read("\"\\u0041\\u0042C\"", buf, sizeof buf) == BusJsonRead::TooLong); }
    /* the edge with plain characters: cap - 1 bytes fit, one more does not */
    for (size_t cap : {2, 3, 8, 64}) {
        std::string whole(cap - 1, 'a'), over(cap, 'a');
        char buf[80];
        CHECK(bus_json_read(("\"" + whole + "\"").c_str(), buf, cap) == BusJsonRead::Ok && std::string(buf) == whole);
        CHECK(bus_json_read(("\"" + over + "\"").c_str(), buf, cap) == BusJsonRead::TooLong);
    }
    /* the wrapper keeps its old contract */
    { char buf[8]; bool too_long = true; CHECK(bus_json_string("\"\\u0041\"", buf, sizeof buf, &too_long) && !too_long && !strcmp(buf, "A")); }
    { char buf[2]; bool too_long = false; CHECK(!bus_json_string("\"ab\"", buf, sizeof buf, &too_long) && too_long); }
    { char buf[8]; bool too_long = true; CHECK(!bus_json_string("\"\\u00zz\"", buf, sizeof buf, &too_long) && !too_long); }
    { char buf[8]; CHECK(bus_json_read("12", buf, sizeof buf) == BusJsonRead::NotString && bus_json_read(nullptr, buf, sizeof buf) == BusJsonRead::NotString); }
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
        CHECK(payload[n - 1] == '}' && strstr(payload, ("\"val\":\"" + v + "\"}").c_str()) && strstr(payload, "\"seq\":7,"));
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
        CHECK(bus_fits(n, sizeof payload) && strstr(payload, "\"val\":87.3}"));
        n = bus_mqtt_state_number(payload, sizeof payload, ns, 4294967295.0, kSrc, 9);
        CHECK(bus_fits(n, sizeof payload) && strstr(payload, "\"val\":4294967295}"));      /* every 32-bit integer stays exact */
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
    json_text_corpus();
    utf8_against_python();
    room_after_escaping();
    numbers_and_topics();
    reader_escapes();
    printf("native_mqtt_json: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
