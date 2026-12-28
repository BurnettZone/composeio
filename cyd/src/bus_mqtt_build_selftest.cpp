/*
 * bus_mqtt_build_selftest.cpp -- what a board publishes with BusTransport::publish, and the will (env native_bus_build).
 *
 * Three things are checked here.  (1) The message of each corpus case (cyd/test/bus_build_corpus_generated.h, written by
 * python/scripts/gen_bus_build_corpus_header.py with Python's own json writer and reader) is built byte for byte, and
 * fits its buffer at the exact size and not one byte below.  (2) The JSON recogniser takes and refuses the texts Python's
 * json.loads takes and refuses, except the texts of the board's own rules, each held by a case.  (3) The rules of a
 * publish: each way to break one is refused with its own code.
 *
 *   pio run -e native_bus_build && .pio/build/native_bus_build/program      Exit 0 = every check passed.
 */
#include "bus_mqtt_build.h"
#include "bus_build_corpus_generated.h"
#include "json_text_corpus_generated.h"

#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static BusPublish from_case(const BusBuildCase& c) {
    BusPublish m;
    m.ns = c.ns;
    m.type = c.is_event ? BusMessageType::Event : BusMessageType::State;
    m.val_json = c.val_json;
    m.evt = c.is_event ? c.evt : nullptr;
    m.data_json = c.data_json;
    m.retain = c.retain != 0;
    m.expiry_s = (uint32_t)c.expiry_s;
    return m;
}

/* ---- 1. the corpus, byte for byte, and at the edge of the buffer ---- */
static void corpus_messages() {
    CHECK(kBusBuildCaseCount > 40);
    for (int i = 0; i < kBusBuildCaseCount; i++) {
        const BusBuildCase& c = kBusBuildCases[i];
        const BusPublish m = from_case(c);
        char out[8192];
        const int n = bus_mqtt_publish_text(out, sizeof out, m, kBusBuildSrc, c.seq);
        if (!(n > 0 && std::string(out) == c.message)) printf("  case %d: board '%s'\n          Python '%s'\n", i, n > 0 ? out : "<refused>", c.message);
        CHECK(n > 0 && (size_t)n == strlen(c.message) && std::string(out) == c.message);
        /* the room: exactly the message and its terminator fits, one byte less does not and is never read as whole */
        char exact[8192];
        const int a = bus_mqtt_publish_text(exact, (size_t)n + 1, m, kBusBuildSrc, c.seq);
        CHECK(a == n && bus_fits(a, (size_t)n + 1) && std::string(exact) == c.message);
        const int b = bus_mqtt_publish_text(exact, (size_t)n, m, kBusBuildSrc, c.seq);
        CHECK(b == n && !bus_fits(b, (size_t)n));
        /* the topic is what Python's transport builds: <prefix>/global/<ns> */
        char topic[128];
        CHECK(bus_mqtt_topic(topic, sizeof topic, "composeio", c.ns) > 0 && std::string(topic) == std::string("composeio/global/") + c.ns);
        CHECK(bus_publish_qos(m) == (c.is_event ? kBusBuildQosEvent : kBusBuildQosState));
    }
    CHECK(kBusBuildRetainState == 1 && kBusBuildRetainEvent == 0);          /* Python's table: a state may be retained, an event is not */
    CHECK(std::string(kBusBuildExpiryKey) == "exp");
}

/* the state builders of text and of a number and the publish builder write one form: the same message for the same value */
static void one_writer_of_the_envelope() {
    for (int i = 0; i < kJsonTextCaseCount; i++) {
        const JsonTextCase& c = kJsonTextCases[i];
        char old_form[1100], new_form[1100];
        const int a = bus_mqtt_state_text(old_form, sizeof old_form, kJsonCorpusNs, c.text, kJsonCorpusSrc, kJsonCorpusSeq);
        const std::string lit = std::string("\"") + c.escaped + "\"";
        BusPublish m; m.ns = kJsonCorpusNs; m.val_json = lit.c_str();
        const int b = bus_mqtt_publish_text(new_form, sizeof new_form, m, kJsonCorpusSrc, kJsonCorpusSeq);
        CHECK(a > 0 && a == b && std::string(old_form) == new_form);
    }
    for (double v : {0.0, -0.5, 87.3, 123456789012.0, 1e-7, 4294967295.0}) {
        char old_form[256], new_form[256], num[40];
        snprintf(num, sizeof num, "%.10g", v);
        const int a = bus_mqtt_state_number(old_form, sizeof old_form, "n/m", v, "s", 9);
        BusPublish m; m.ns = "n/m"; m.val_json = num;
        const int b = bus_mqtt_publish_text(new_form, sizeof new_form, m, "s", 9);
        CHECK(a > 0 && a == b && std::string(old_form) == new_form);
    }
}

/* ---- 2. the recogniser against Python's json.loads ---- */
static void recogniser_against_python() {
    int refused_by_rule = 0;
    for (int i = 0; i < kBusJsonCaseCount; i++) {
        const BusJsonCase& c = kBusJsonCases[i];
        const bool got = bus_json_valid(c.text, strlen(c.text));
        if (got != (c.board_takes != 0)) printf("  json case %d: '%s' board %d expected %d\n", i, c.text, (int)got, c.board_takes);
        CHECK(got == (c.board_takes != 0));
        if (c.python_takes != c.board_takes) {
            CHECK(c.rule[0] != '\0');                       /* a difference from Python has a named rule ... */
            bool known = false;
            for (int k = 0; k < kBusJsonRuleCount; k++) known |= std::string(kBusJsonRules[k].name) == c.rule;
            CHECK(known);                                    /* ... that the corpus lists */
            refused_by_rule++;
        }
    }
    CHECK(refused_by_rule >= 10);
    /* the rules of the board that differ from Python, one case each, so a change of a rule shows */
    CHECK(!bus_json_valid("NaN", 3) && !bus_json_valid("[Infinity]", 10));
    CHECK(!bus_json_valid("\"\\ud800\"", 8) && !bus_json_valid("\"\\udc00\"", 8) && bus_json_valid("\"\\ud83d\\ude00\"", 14));
    CHECK(bus_json_valid("[[[[[[[[1]]]]]]]]", 17) && !bus_json_valid("[[[[[[[[[1]]]]]]]]]", 19));   /* 8 deep, 9 deep */
    CHECK(bus_json_valid("1e999", 5));                      /* the limit stated in bus_mqtt_build.h */
    /* the object check: a text that is a value but not an object is not data */
    CHECK(bus_json_object_valid("{}", 2) && bus_json_object_valid(" {\"a\":1} ", 9));
    CHECK(!bus_json_object_valid("[]", 2) && !bus_json_object_valid("1", 1) && !bus_json_object_valid("\"{}\"", 4) && !bus_json_object_valid("{", 1));
    /* a text with its end cut at every position is refused unless the cut text is itself a whole value */
    const char* whole = "{\"a\":[1,2.5e3,{\"b\":\"c\\u00e9\\n\"}],\"d\":null,\"e\":true}";
    const size_t wl = strlen(whole);
    CHECK(bus_json_valid(whole, wl));
    for (size_t k = 0; k < wl; k++) CHECK(!bus_json_valid(whole, k));
}

/* ---- 3. the rules of a publish ---- */
static BusPublish st(const char* ns = "a/b", const char* val = "{\"k\":1}") {
    BusPublish m; m.ns = ns; m.val_json = val; return m;
}
static BusPublish ev(const char* ns = "a/b", const char* evt = "e", const char* data = "{\"k\":1}") {
    BusPublish m; m.ns = ns; m.type = BusMessageType::Event; m.evt = evt; m.data_json = data; return m;
}
static int code_of(const BusPublish& m) {
    char out[1024];
    return bus_mqtt_publish_text(out, sizeof out, m, "src", 1);
}

static void rules() {
    CHECK(code_of(st()) > 0 && code_of(ev()) > 0);
    /* type */
    for (BusMessageType t : {BusMessageType::ConfigPush, BusMessageType::ConfigRequest, BusMessageType::Heartbeat, BusMessageType::Discovery,
                             BusMessageType::TimeSync, BusMessageType::Binding, BusMessageType::Ack, BusMessageType::LogEntry}) {
        BusPublish m = st(); m.type = t;
        CHECK(code_of(m) == kBusPublishBadType);
    }
    /* the name */
    CHECK(code_of(st(nullptr)) == kBusPublishBadName && code_of(st("")) == kBusPublishBadName);
    const std::string n95(95, 'n'), n96(96, 'n');
    CHECK(code_of(st(n95.c_str())) > 0 && code_of(st(n96.c_str())) == kBusPublishBadName);
    CHECK(code_of(st("caf\xc3")) == kBusJsonInvalidText);
    /* the value of a state */
    CHECK(code_of(st("a/b", "{\"a\":1,}")) == kBusPublishBadValue && code_of(st("a/b", "{")) == kBusPublishBadValue);
    CHECK(code_of(st("a/b", "")) == kBusPublishBadValue && code_of(st("a/b", "bare")) == kBusPublishBadValue);
    CHECK(code_of(st("a/b", "{\"a\":\"x\ny\"}")) == kBusPublishBadValue);            /* a raw control character in a string */
    CHECK(code_of(st("a/b", "[[[[[[[[[1]]]]]]]]]")) == kBusPublishBadValue);          /* 9 deep */
    CHECK(code_of(st("a/b", "[[[[[[[[1]]]]]]]]")) > 0);                                /* 8 deep */
    CHECK(code_of(st("a/b", "\"\\ud800\"")) == kBusPublishBadValue);
    CHECK(code_of(st("a/b", "{\"a\":1} {\"b\":2}")) == kBusPublishBadValue);           /* two values */
    CHECK(code_of(st("a/b", "\"caf\xc3\"")) == kBusPublishBadValue);                  /* not UTF-8 */
    CHECK(code_of(st("a/b", nullptr)) > 0);                                            /* no value: left out */
    { char out[256]; BusPublish m = st("a/b", nullptr); bus_mqtt_publish_text(out, sizeof out, m, "s", 1); CHECK(!strstr(out, "\"val\"")); }
    /* an event */
    CHECK(code_of(ev("a/b", "")) == kBusPublishBadEvt && code_of(ev("a/b", nullptr)) == kBusPublishBadEvt);
    const std::string e23(23, 'e'), e24(24, 'e');
    CHECK(code_of(ev("a/b", e23.c_str())) > 0 && code_of(ev("a/b", e24.c_str())) == kBusPublishBadEvt);
    CHECK(code_of(ev("a/b", "caf\xc3")) == kBusJsonInvalidText);
    CHECK(code_of(ev("a/b", "e", "[1]")) == kBusPublishBadData && code_of(ev("a/b", "e", "{")) == kBusPublishBadData);
    CHECK(code_of(ev("a/b", "e", "1")) == kBusPublishBadData && code_of(ev("a/b", "e", "{\"a\":1,}")) == kBusPublishBadData);
    CHECK(code_of(ev("a/b", "e", nullptr)) > 0);
    { BusPublish m = ev(); m.retain = true; CHECK(code_of(m) == kBusPublishRetainEvent); }
    { BusPublish m = ev(); m.val_json = "1"; CHECK(code_of(m) == kBusPublishMisplaced); }
    { BusPublish m = st(); m.evt = "e"; CHECK(code_of(m) == kBusPublishMisplaced); }
    { BusPublish m = st(); m.data_json = "{}"; CHECK(code_of(m) == kBusPublishMisplaced); }
    /* the age limit */
    { BusPublish m = st(); m.expiry_s = 90; CHECK(code_of(m) == kBusPublishExpiryUnretained); m.retain = true; CHECK(code_of(m) > 0); }
    { BusPublish m = ev(); m.expiry_s = 90; CHECK(code_of(m) < 0); }
    { char out[256]; BusPublish m = st(); m.retain = true; bus_mqtt_publish_text(out, sizeof out, m, "s", 1); CHECK(!strstr(out, "\"exp\"")); }
    /* an event tag is escaped */
    { char out[256]; BusPublish m = ev("a/b", "q\"u\\o"); bus_mqtt_publish_text(out, sizeof out, m, "s", 1); CHECK(strstr(out, "\"evt\":\"q\\\"u\\\\o\"") != nullptr); }
    /* every refusal has words */
    for (int c : {kBusPublishBadValue, kBusPublishBadData, kBusPublishBadType, kBusPublishBadName, kBusPublishBadEvt, kBusPublishRetainEvent,
                  kBusPublishMisplaced, kBusPublishExpiryUnretained, kBusPublishFromClientTask, kBusPublishWillShape, kBusPublishWillStarted,
                  kBusPublishNoRoom, kBusJsonInvalidText, kBusTopicWildcard})
        CHECK(std::string(bus_publish_why(c)) != "refused");
}

int main() {
    corpus_messages();
    one_writer_of_the_envelope();
    recogniser_against_python();
    rules();
    printf("%d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
