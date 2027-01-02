/*
 * bus_mqtt_build_selftest.cpp -- what a board publishes with BusTransport::publish, and the will (env native_bus_build).
 *
 * What is checked here.  (1) The message of each corpus case (cyd/test/bus_build_corpus_generated.h, written by
 * python/scripts/gen_bus_build_corpus_header.py with Python's own json writer and reader) is built byte for byte, and
 * fits its buffer at the exact size and not one byte below.  (2) The JSON recogniser takes and refuses the texts Python's
 * json.loads takes and refuses, except the texts of the board's own rules, each held by a case.  (3) The rules of a
 * publish: each way to break one is refused with its own code, and publish answers Refused, NotConnected,
 * ClientDeclined or Handed.  (4) The will: a stand-in broker keeps the will and the retained state, and the caller's own
 * publish after a connect replaces what the will left; a refused will leaves the one before it alone.  (6) A broken
 * message is refused and counted whether or not the client is started or connected.  (7) A will that does not fit the
 * client's CONNECT message is refused, at its edge to the byte.  (8) The core counts as started once the client really
 * started.  (9) A build with only the will setting refuses a publish and counts it.  (10) What the board writes is read
 * by the board's reader, and what Python writes too (nested src, type, ns and scope in val and in data).
 *
 *   pio run -e native_bus_build && .pio/build/native_bus_build/program      Exit 0 = every check passed.
 * The two tasks of publish (the client's own task and the others) are in bus_publish_tsan_selftest.cpp.
 */
#include "bus_mqtt_build.h"
#include "bus_mqtt_read.h"
#include "bus_publish_core.h"
#include "bus_transport.h"
#include "bus_build_corpus_generated.h"
#include "json_text_corpus_generated.h"

#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>
#include <cstdint>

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
    for (double v : {0.0, -0.5, 87.3, 12345678901.0, 1e-7, 4294967295.0}) {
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
                  kBusPublishNoRoom, kBusPublishWillTooBig, kBusJsonInvalidText, kBusTopicWildcard})
        CHECK(std::string(bus_publish_why(c)) != "refused");
}

/* ---- the stand-in broker and client ---- */
struct StandInBroker {
    std::map<std::string, std::string> retained;
    std::vector<std::string> live;                    /* messages that were not retained, in order */
    struct Will { std::string topic, msg; int retain = 0, qos = 0; bool set = false; } will;
    int connects = 0;
    void connect(const BusWillView& w) {              /* the CONNECT packet, with the will the client was started with */
        connects++;
        will = Will();
        if (w.topic) { will.topic = w.topic; will.msg = std::string(w.msg, (size_t)w.msg_len); will.retain = w.retain; will.qos = w.qos; will.set = true; }
    }
    void publish(const char* topic, const char* payload, int /*qos*/, int retain) {
        if (retain) retained[topic] = payload; else live.push_back(std::string(topic) + " " + payload);
    }
    void dies_unclean() {                             /* the connection ends without a clean stop: the broker publishes the will */
        if (will.set) publish(will.topic.c_str(), will.msg.c_str(), will.qos, will.retain);
        will = Will();
    }
};

struct HostPort {
    StandInBroker* broker = nullptr;
    bool has_lock = true, locked = false, on_task = false, is_connected = true, decline = false;
    std::string id = "iwbox";
    unsigned long seq = 0;
    int64_t now = 1000000;
    int sends = 0, lock_calls = 0;
    size_t user_len = 0, pass_len = 0;                 /* the login the client will connect with */
    void count_lock() {}                               /* one task: nothing to guard (native_bus_build_tsan holds the guard to account) */
    void count_unlock() {}
    void login(size_t* user, size_t* pass) { *user = user_len; *pass = pass_len; }
    bool lock() { lock_calls++; if (!has_lock) return false; locked = true; return true; }
    void unlock() { locked = false; }
    bool on_client_task() { return on_task; }
    bool connected() { return is_connected; }
    const char* client_id() { return id.c_str(); }
    unsigned long seq_next() { return seq + 1; }
    void seq_commit() { seq++; }
    int client_send(const char* topic, const char* payload, int qos, int retain) {
        if (decline) return -1;
        sends++;
        if (broker) broker->publish(topic, payload, qos, retain);
        return 1;
    }
    int64_t now_us() { return now; }
};

typedef BusPublishCore<HostPort, 512, 256> Core;

static std::string status_msg(const char* val, unsigned long seq, bool exp = true) {
    char out[512];
    BusPublish m = st("print_services/imagewriter/status", val);
    m.retain = true; m.expiry_s = exp ? 90 : 0;
    bus_mqtt_publish_text(out, sizeof out, m, "iwbox", seq);
    return out;
}
static const char* kStatusTopic = "composeio/global/print_services/imagewriter/status";

static void answers_and_counts() {
    StandInBroker br; HostPort port; port.broker = &br;
    BusTextRefusals refused;
    Core core(port, "composeio", refused);
    /* handed: the message is what the corpus case says, on the topic of its name, retained when asked */
    BusPublish m = st("print_services/imagewriter/status", "{\"state\":\"ready\"}");
    m.retain = true; m.expiry_s = 90;
    BusPublishResult r = core.publish(m);
    CHECK(r.send == BusSend::Handed && core.handed() == 1);
    CHECK(br.retained.count(kStatusTopic) == 1 && br.retained[kStatusTopic] == status_msg("{\"state\":\"ready\"}", 1));
    CHECK(port.seq == 1 && !port.locked);
    /* an event is not retained and goes out at qos 0 */
    r = core.publish(ev("print_services/imagewriter/result", "result", "{\"job_id\":\"j1\"}"));
    CHECK(r.send == BusSend::Handed && br.live.size() == 1 && br.retained.size() == 1);
    CHECK(br.live[0].find("\"evt\":\"result\",\"data\":{\"job_id\":\"j1\"}") != std::string::npos);
    /* refused by us: nothing is sent, the sequence number is not used, the count and the first line are due */
    const int sends = port.sends; const unsigned long seq = port.seq;
    r = core.publish(st("a/b", "{\"a\":1,}"));
    CHECK(r.send == BusSend::Refused && r.code == kBusPublishBadValue && r.say && r.total == 1 && refused.total == 1);
    CHECK(port.sends == sends && port.seq == seq && !port.locked);
    r = core.publish(st("a/b", "{\"a\":1,}"));
    CHECK(r.send == BusSend::Refused && !r.say && r.total == 2);                  /* the second within 10 s is counted, not said */
    port.now += kBusRefusalLogIntervalUs;
    r = core.publish(st("a/b", "{\"a\":1,}"));
    CHECK(r.say && r.total == 3);                                                  /* 10 s on, the line is due again */
    r = core.publish(st("a/+/b"));
    CHECK(r.send == BusSend::Refused && r.code == kBusTopicWildcard && refused.total == 4);
    /* a name with a wildcard is refused by the topic, a bad name is refused before a topic is built */
    r = core.publish(st(nullptr));
    CHECK(r.send == BusSend::Refused && r.code == kBusPublishBadName);
    /* not connected: well formed, and nothing sent */
    port.is_connected = false;
    r = core.publish(st());
    CHECK(r.send == BusSend::NotConnected && core.not_connected() == 1 && port.sends == sends && port.seq == seq);
    r = core.publish(st("a/b", "{"));
    CHECK(r.send == BusSend::Refused);                                             /* a bad message is refused whether connected or not */
    port.is_connected = true;
    /* the client says no: its own answer, the sequence number is kept */
    port.decline = true;
    r = core.publish(st());
    CHECK(r.send == BusSend::ClientDeclined && core.declined() == 1 && port.seq == seq);
    port.decline = false;
    /* before start there is no lock: not connected, and the lock was asked for */
    port.has_lock = false;
    r = core.publish(st());
    CHECK(r.send == BusSend::NotConnected && port.sends == sends);
    port.has_lock = true;
    /* the four answers are four different values */
    CHECK(BusSend::Refused != BusSend::NotConnected && BusSend::NotConnected != BusSend::ClientDeclined && BusSend::ClientDeclined != BusSend::Handed
          && BusSend::Refused != BusSend::Handed);
    /* the default of a transport that has no publish */
    struct Bare : BusTransport {
        const char* name() const override { return "bare"; } bool needs_network() const override { return false; }
        bool start(const char*) override { return true; } void stop() override {} bool connected() const override { return false; }
        void subscribe(const char*) override {} void set_subscriptions(const char* const*, size_t) override {}
        bool poll(BusEvent*) override { return false; } size_t pending() const override { return 0; }
        int64_t pending_since_us() const override { return 0; } void publish_state(const char*, const char*) override {}
        void publish_number(const char*, double) override {}
        bool publish_raw(const char*, BusMessageType, const uint8_t*, size_t) override { return false; }
        size_t max_raw_value() const override { return 0; }
    } bare;
    CHECK(bare.publish(st()) == BusSend::Refused && !bare.set_will("x", st()) && bare.connect_count() == 0);
}

/* a message of exactly the room fits, one byte more is refused whole and counted */
static void edge_of_the_buffer() {
    HostPort port; BusTextRefusals refused;
    typedef BusPublishCore<HostPort, 160, 0> Small;
    Small core(port, "composeio", refused);
    char out[512];
    const int base = bus_mqtt_publish_text(out, sizeof out, st("a/b", "\"\""), "iwbox", 1);   /* the message with an empty text as value */
    for (size_t target : {(size_t)159, (size_t)160}) {                                        /* the buffer holds 160 bytes with its terminator */
        const std::string val = "\"" + std::string(target - (size_t)base, 'x') + "\"";
        BusPublish m = st("a/b", val.c_str());
        const int n = bus_mqtt_publish_text(out, sizeof out, m, "iwbox", 1);
        CHECK((size_t)n == target);
        const BusPublishResult r = core.publish(m);
        if (target == 159) CHECK(r.send == BusSend::Handed);
        else CHECK(r.send == BusSend::Refused && r.needed == 160 && r.room == 159);
    }
    CHECK(refused.total == 1);
    /* a topic over its 128 bytes: a prefix that makes it long */
    BusPublish m = st("a/b");
    HostPort port2; BusTextRefusals refused2;
    Small core2(port2, "pppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppp", refused2);
    const BusPublishResult r = core2.publish(m);
    CHECK(r.send == BusSend::Refused && r.needed > 127 && r.room == 127 && refused2.total == 1);
}

/* the cap is zero: no message is built, the answer is Refused with its own code */
static void cap_zero() {
    HostPort port; BusTextRefusals refused;
    BusPublishCore<HostPort, 0, 0> core(port, "composeio", refused);
    const BusPublishResult r = core.publish(st());
    CHECK(r.send == BusSend::Refused && r.code == kBusPublishNoRoom && port.lock_calls == 0 && port.sends == 0);
    BusPublishResult why;
    CHECK(!core.set_will("iwbox", st(), &why) && why.code == kBusPublishNoRoom);
    CHECK(kBusPublishCap == 0 && kBusWillCap == 0);                                  /* the defaults of this build */
}

/* ---- 4. the will ---- */
static BusPublish will_of(const char* val) {
    BusPublish m = st("print_services/imagewriter/status", val);
    m.retain = true;
    return m;
}

static void the_will() {
    StandInBroker br; HostPort port; port.broker = &br;
    BusTextRefusals refused;
    Core core(port, "composeio", refused);
    /* shape: a will is a retained state */
    BusPublishResult why;
    { BusPublish m = will_of("{\"state\":\"offline\"}"); m.retain = false; CHECK(!core.set_will("iwbox", m, &why) && why.code == kBusPublishWillShape); }
    { BusPublish m = ev("a/b"); m.retain = true; CHECK(!core.set_will("iwbox", m, &why)); }
    { CHECK(!core.set_will("iwbox", will_of("{"), &why) && why.code == kBusPublishBadValue); }
    CHECK(core.will().topic == nullptr);                                              /* nothing was kept by a refused will */
    CHECK(core.set_will("iwbox", will_of("{\"state\":\"offline\"}"), &why));
    const BusWillView w = core.will();
    CHECK(w.topic && std::string(w.topic) == kStatusTopic && w.qos == 1 && w.retain == 1);
    CHECK(w.msg && std::string(w.msg, (size_t)w.msg_len) == status_msg("{\"state\":\"offline\"}", 0, false));      /* built by the same builder: src is the client id, seq 0 */
    CHECK(w.msg_len == (int)strlen(w.msg));
    /* a will for another client id makes start refuse */
    CHECK(!core.start_client("another", [] { return true; }) && !core.started());
    CHECK(core.start_client("iwbox", [] { return true; }) && core.started());
    /* after start a will is refused and the one kept stays */
    CHECK(!core.set_will("iwbox", will_of("{\"state\":\"gone\"}"), &why) && why.code == kBusPublishWillStarted);
    CHECK(std::string(core.will().msg, (size_t)core.will().msg_len) == status_msg("{\"state\":\"offline\"}", 0, false));

    /* the broker holds the will for the client's connection; the caller publishes its live state after each connect */
    br.connect(core.will());
    core.note_connected();
    CHECK(core.connect_count() == 1 && br.will.set && br.will.retain == 1);
    uint32_t seen = 0;
    auto caller_loop = [&](bool republish) {            /* the caller's loop: a rising connect_count means publish the state again */
        if (core.connect_count() != seen) {
            seen = core.connect_count();
            if (republish) {
                BusPublish m = st("print_services/imagewriter/status", "{\"state\":\"ready\"}");
                m.retain = true; m.expiry_s = 90;
                core.publish(m);
            }
        }
    };
    caller_loop(true);
    CHECK(br.retained[kStatusTopic] == status_msg("{\"state\":\"ready\"}", 1));        /* the live state replaced what was there */
    br.dies_unclean();                                                                  /* the board loses power: the broker publishes the will */
    CHECK(br.retained[kStatusTopic] == status_msg("{\"state\":\"offline\"}", 0, false));
    /* it comes back: until its own publish the retained state is still the will's */
    br.connect(core.will());
    core.note_connected();
    CHECK(core.connect_count() == 2);
    CHECK(br.retained[kStatusTopic] == status_msg("{\"state\":\"offline\"}", 0, false));
    caller_loop(true);
    CHECK(br.retained[kStatusTopic] == status_msg("{\"state\":\"ready\"}", 2));
    /* a caller that does not publish after a connect leaves the will's offline standing, whatever the board does next */
    br.dies_unclean();
    br.connect(core.will());
    core.note_connected();
    caller_loop(false);
    CHECK(core.connect_count() == 3 && br.retained[kStatusTopic] == status_msg("{\"state\":\"offline\"}", 0, false));
    /* a clean stop sends no will */
    br.will = StandInBroker::Will();
    br.connect(core.will());
    const std::string before = br.retained[kStatusTopic];
    br.will = StandInBroker::Will();     /* the client sent DISCONNECT: the broker drops the will */
    br.dies_unclean();
    CHECK(br.retained[kStatusTopic] == before);
}

static void will_edge() {
    HostPort port; BusTextRefusals refused;
    typedef BusPublishCore<HostPort, 512, 120> Core120;
    Core120 core(port, "composeio", refused);
    BusPublishResult why;
    /* a will message of exactly the room, then one byte more */
    char out[512];
    const int base = bus_mqtt_publish_text(out, sizeof out, will_of("\"\""), "iwbox", 0);
    CHECK(base > 0 && (size_t)base < 120 - 2);
    std::string fits = "\"" + std::string(120 - 1 - (size_t)base, 'x') + "\"", over = "\"" + std::string(120 - (size_t)base, 'x') + "\"";
    CHECK(!core.set_will("iwbox", will_of(over.c_str()), &why) && why.needed == 120 && why.room == 119);
    CHECK(core.set_will("iwbox", will_of(fits.c_str()), &why) && core.will().msg_len == 119);
}

/* ---- 5. a refused will leaves the will before it alone ---- */
struct WillSnap {
    bool set = false;
    std::string topic, msg;
    int len = 0;
    template <class C> explicit WillSnap(const C& core) {
        const BusWillView v = core.will();
        set = v.topic != nullptr;
        if (!set) return;
        topic = v.topic;
        msg.assign(v.msg, (size_t)v.msg_len + 1);        /* the terminator too */
        len = v.msg_len;
    }
    bool same(const WillSnap& o) const { return set == o.set && topic == o.topic && msg == o.msg && len == o.len; }
};

static void a_refused_will_leaves_the_first_alone() {
    const std::string long_val = "\"" + std::string(300, 'x') + "\"";           /* the message needs more than 256 bytes */
    const std::string id32(32, 'k');                                            /* one byte over what will_id_ holds with its terminator */
    const std::string long_id(40, 'i');                                         /* will_id_ holds 31 bytes and the terminator */
    struct Bad { const char* what; BusPublish m; const char* id; bool counted; };
    BusPublish not_retained = will_of("{\"state\":\"x\"}"); not_retained.retain = false;
    BusPublish an_event = ev("a/b"); an_event.retain = true;
    std::vector<Bad> bad = {
        {"broken value", will_of("{"), "second", true},
        {"value too long", will_of(long_val.c_str()), "second", true},
        {"empty name", st("", "1"), "second", true},
        {"null name", st(nullptr), "second", true},
        {"name with +", st("a/+/b", "1"), "second", true},
        {"name with #", st("a/#", "1"), "second", true},
        {"event", an_event, "second", false},
        {"not retained", not_retained, "second", false},
        {"bad UTF-8 in the name", st("a/\xff", "1"), "second", true},
        {"bad UTF-8 in the value", will_of("\"\xff\""), "second", true},
        {"bad UTF-8 in the client id", will_of("{\"state\":\"x\"}"), "bx\xff", true},
        {"client id of 32 bytes", will_of("{\"state\":\"x\"}"), id32.c_str(), true},
        {"client id too long", will_of("{\"state\":\"x\"}"), long_id.c_str(), true},
    };
    for (Bad& b : bad) {
        b.m.retain = (b.m.type == BusMessageType::Event || !strcmp(b.what, "not retained")) ? b.m.retain : true;
        HostPort port; BusTextRefusals refused;
        Core core(port, "composeio", refused);
        BusPublishResult why;
        CHECK(core.set_will("iwbox", will_of("{\"state\":\"offline\"}"), &why));
        const WillSnap first(core);
        const uint32_t counted = refused.total;
        const bool ok = core.set_will(b.id, b.m, &why);
        if (ok) printf("  accepted: %s\n", b.what);
        CHECK(!ok);
        const WillSnap after(core);
        if (!first.same(after)) printf("  changed by: %s\n", b.what);
        CHECK(first.same(after));
        CHECK(first.set && first.len == (int)strlen(core.will().msg));
        CHECK(refused.total == counted + (b.counted ? 1u : 0u));                   /* one refusal counts once */
        CHECK(core.may_start("iwbox") && !core.may_start("another"));          /* the first client id still stands */
    }
    /* a refusal as the very first call leaves no will, and start() takes any id */
    for (Bad& b : bad) {
        HostPort port; BusTextRefusals refused;
        Core core(port, "composeio", refused);
        CHECK(!core.set_will(b.id, b.m) && core.will().topic == nullptr && core.may_start("another"));
    }
    /* a second good will replaces the first whole, with its id */
    HostPort port; BusTextRefusals refused;
    Core core(port, "composeio", refused);
    CHECK(core.set_will("iwbox", will_of("{\"state\":\"offline\"}")));
    BusPublish second = st("other/place/status", "{\"state\":\"gone\",\"why\":\"x\"}"); second.retain = true;
    CHECK(core.set_will("second", second));
    const BusWillView v = core.will();
    char want[512];
    bus_mqtt_publish_text(want, sizeof want, second, "second", 0);
    CHECK(v.topic && std::string(v.topic) == "composeio/global/other/place/status" && std::string(v.msg, (size_t)v.msg_len) == want);
    CHECK(v.msg_len == (int)strlen(want) && !core.may_start("iwbox") && core.may_start("second"));
    /* a client id of 31 bytes fits will_id_ and is kept whole */
    HostPort port2; BusTextRefusals refused2;
    Core core2(port2, "composeio", refused2);
    const std::string id31(31, 'k');
    CHECK(core2.set_will(id31.c_str(), will_of("{\"state\":\"x\"}")) && core2.may_start(id31.c_str()));
}

/* ---- 6. a broken message is refused and counted whether or not the client is started or connected ---- */
static void a_broken_message_is_refused_before_the_connection() {
    const std::string too_big = "\"" + std::string(600, 'x') + "\"";            /* the message needs more than the 512 bytes of the buffer */
    struct Broken { const char* what; BusPublish m; int code; };
    BusPublish retained_event = ev("a/b"); retained_event.retain = true;
    BusPublish wrong_age = st(); wrong_age.expiry_s = 90;
    const std::vector<Broken> broken = {
        {"broken value", st("a/b", "{\"a\":1,}"), kBusPublishBadValue},
        {"name with #", st("a/#", "1"), kBusTopicWildcard},
        {"name with +", st("a/+/b", "1"), kBusTopicWildcard},
        {"no name", st(nullptr), kBusPublishBadName},
        {"empty name", st("", "1"), kBusPublishBadName},
        {"name not UTF-8", st("a/\xff", "1"), kBusJsonInvalidText},
        {"event with retain", retained_event, kBusPublishRetainEvent},
        {"age on a state that is not retained", wrong_age, kBusPublishExpiryUnretained},
        {"message over the buffer", st("a/b", too_big.c_str()), kBusPublishNoRoom},
    };
    for (int started = 0; started < 2; started++) {
        for (int connected = 0; connected < 2; connected++) {
            HostPort port; BusTextRefusals refused;
            port.has_lock = started != 0; port.is_connected = connected != 0;
            Core core(port, "composeio", refused);
            uint32_t n = 0;
            for (const Broken& b : broken) {
                const BusPublishResult r = core.publish(b.m);
                n++;
                const bool ok = r.send == BusSend::Refused && r.code == b.code && r.total == n && refused.total == n;
                if (!ok) printf("  started %d connected %d: %s: send %d code %d total %u (want code %d total %u)\n", started, connected, b.what,
                                (int)r.send, r.code, (unsigned)r.total, b.code, (unsigned)n);
                CHECK(ok);
                CHECK(port.sends == 0 && port.seq == 0 && core.not_connected() == 0 && core.handed() == 0 && !port.locked);
            }
            CHECK(refused.total == broken.size());
            /* a good message: the connection decides, and it is not counted as a refusal */
            const BusPublishResult g = core.publish(st());
            CHECK(refused.total == broken.size());
            if (started && connected) CHECK(g.send == BusSend::Handed && port.sends == 1);
            else CHECK(g.send == BusSend::NotConnected && core.not_connected() == 1 && port.sends == 0);
        }
    }
    /* the line is due for the first refusal, and again 10 s on, started or not */
    for (int started = 0; started < 2; started++) {
        HostPort port; BusTextRefusals refused;
        port.has_lock = started != 0;
        Core core(port, "composeio", refused);
        CHECK(core.publish(st("a/b", "{")).say);
        CHECK(!core.publish(st("a/b", "{")).say);
        port.now += kBusRefusalLogIntervalUs;
        CHECK(core.publish(st("a/b", "{")).say && refused.total == 3);
    }
    /* before start the size is measured with the id and the sequence number of the port: one byte over the room is refused too */
    HostPort port; port.has_lock = false; BusTextRefusals refused;
    typedef BusPublishCore<HostPort, 160, 0> Small;
    Small core(port, "composeio", refused);
    char out[512];
    const int base = bus_mqtt_publish_text(out, sizeof out, st("a/b", "\"\""), "iwbox", 1);
    const std::string fits = "\"" + std::string(159 - (size_t)base, 'x') + "\"", over = "\"" + std::string(160 - (size_t)base, 'x') + "\"";
    CHECK(core.publish(st("a/b", fits.c_str())).send == BusSend::NotConnected && refused.total == 0);
    const BusPublishResult r = core.publish(st("a/b", over.c_str()));
    CHECK(r.send == BusSend::Refused && r.needed == 160 && r.room == 159 && refused.total == 1);
}

/* ---- 6b. before start, the size is measured with the id the board will use, when a will has told it ---- */
/* Before start() the port's id is still the board's default (the real id is set by start()).  A will is built for one client
 * id and start() refuses another, so the will's id is the id the board will have: publish measures with it.  With no will the
 * id is not known, and the default is used: a message at the very edge of the room can be answered differently before and
 * after start (the limit the header of bus_publish_core.h and spec 01 state). */
static void before_start_the_size_is_measured_with_the_id_of_the_will() {
    typedef BusPublishCore<HostPort, 200, 200> Edge;
    const std::string fallback = "cyd-display";
    for (const std::string id : {std::string("cyd-a1b2c3d4e5f6a7b8c9d0"), std::string("c3")}) {
        int edge_cases = 0;
        for (size_t n = 1; n < 220; n++) {
            const std::string val = "\"" + std::string(n, 'a') + "\"";
            HostPort before; before.has_lock = false; before.id = fallback;           /* what the port says before start() */
            BusTextRefusals r1;
            Edge unstarted(before, "composeio", r1);
            CHECK(unstarted.set_will(id.c_str(), will_of("\"up\"")));
            const BusPublishResult a = unstarted.publish(st("x", val.c_str()));
            HostPort after; after.id = id;                                              /* start() has set the id */
            BusTextRefusals r2;
            Edge started(after, "composeio", r2);
            CHECK(started.set_will(id.c_str(), will_of("\"up\"")));
            const BusPublishResult b = started.publish(st("x", val.c_str()));
            const bool same = (a.send == BusSend::Refused) == (b.send == BusSend::Refused) && r1.total == r2.total;
            if (!same) printf("  id %s, value of %zu bytes: before start %d, after %d\n", id.c_str(), val.size(), (int)a.send, (int)b.send);
            CHECK(same);
            if (b.send == BusSend::Refused && b.needed == 200) edge_cases++;          /* the room is passed by one byte */
        }
        CHECK(edge_cases == 1);
    }
    /* no will: the id is not known before start, the default is used, and the edge moves with the real id (the stated limit) */
    const std::string id = "cyd-a1b2c3d4e5f6a7b8c9d0";
    int differ = 0;
    for (size_t n = 1; n < 220; n++) {
        const std::string val = "\"" + std::string(n, 'a') + "\"";
        HostPort before; before.has_lock = false; before.id = fallback;
        BusTextRefusals r1; Edge unstarted(before, "composeio", r1);
        HostPort after; after.id = id;
        BusTextRefusals r2; Edge started(after, "composeio", r2);
        if ((unstarted.publish(st("x", val.c_str())).send == BusSend::Refused) != (started.publish(st("x", val.c_str())).send == BusSend::Refused)) differ++;
    }
    CHECK(differ == (int)(id.size() - fallback.size()));
}

/* ---- 7. a will that does not fit the CONNECT message is refused ---- */
static void a_will_that_does_not_fit_the_connect_message() {
    /* the room is the client's buffer: this Core has 300 bytes of it, and 600 of will */
    typedef BusPublishCore<HostPort, 512, 600, 300> Tight;
    const std::string id = "iwbox";
    const std::string topic = "composeio/global/print_services/imagewriter/status";
    char out[1024];
    const int base = bus_mqtt_publish_text(out, sizeof out, will_of("\"\""), id.c_str(), 0);       /* the message with an empty text */
    struct Login { size_t user, pass; };
    for (Login lg : {Login{0, 0}, Login{4, 0}, Login{0, 6}, Login{4, 6}}) {
        /* the sum written out: 5 (fixed header) + 10 (variable header, 3.1.1) + 2 + the client id + 2 + the topic + 2 + the message,
         * and 2 + the user name, and 2 + the password (and 2 more for an empty user name before a password) */
        const size_t login = (lg.user ? 2 + lg.user : 0) + (lg.pass ? (lg.user ? 0 : 2) + 2 + lg.pass : 0);
        const size_t fixed = 5 + 10 + 2 + id.size() + 2 + topic.size() + 2 + login;
        for (size_t target : {(size_t)299, (size_t)300, (size_t)301}) {
            const size_t msg_len = target - fixed;
            const std::string val = "\"" + std::string(msg_len - (size_t)base, 'x') + "\"";
            HostPort port; port.user_len = lg.user; port.pass_len = lg.pass;
            BusTextRefusals refused;
            Tight core(port, "composeio", refused);
            BusPublishResult why;
            const bool ok = core.set_will(id.c_str(), will_of(val.c_str()), &why);
            if (ok != (target <= 300)) printf("  login %zu/%zu, connect message of %zu bytes: %s\n", lg.user, lg.pass, target, ok ? "accepted" : "refused");
            CHECK(ok == (target <= 300));
            if (ok) {
                CHECK(core.will().msg_len == (int)msg_len && refused.total == 0);
            } else {
                CHECK(why.send == BusSend::Refused && why.code == kBusPublishWillTooBig && why.needed == 301 && why.room == 300);
                CHECK(refused.total == 1 && why.total == 1 && why.say && core.will().topic == nullptr);
            }
            CHECK(bus_mqtt_connect_size(id.size(), topic.size(), msg_len, lg.user, lg.pass) == target);
        }
    }
    /* a refused will leaves the will before it alone, and counts once */
    {
        HostPort port; BusTextRefusals refused;
        Tight core(port, "composeio", refused);
        CHECK(core.set_will(id.c_str(), will_of("{\"state\":\"offline\"}")));
        const WillSnap first(core);
        const std::string big = "\"" + std::string(400, 'x') + "\"";
        BusPublishResult why;
        CHECK(!core.set_will(id.c_str(), will_of(big.c_str()), &why) && why.code == kBusPublishWillTooBig);
        CHECK(first.same(WillSnap(core)) && refused.total == 1);
    }
    /* the build's own buffer: a will of the biggest size that fits it, and one byte more (no number written here) */
    typedef BusPublishCore<HostPort, 512, kBusMqttBuffer + 512> Wide;
    const size_t fixed = 5 + 10 + 2 + id.size() + 2 + topic.size() + 2;
    const std::string fits = "\"" + std::string(kBusMqttBuffer - fixed - (size_t)base, 'x') + "\"";
    const std::string over = "\"" + std::string(kBusMqttBuffer + 1 - fixed - (size_t)base, 'x') + "\"";
    HostPort port; BusTextRefusals refused;
    Wide core(port, "composeio", refused);
    BusPublishResult why;
    CHECK(!core.set_will(id.c_str(), will_of(over.c_str()), &why) && why.code == kBusPublishWillTooBig && why.needed == (int)kBusMqttBuffer + 1 && why.room == kBusMqttBuffer);
    CHECK(core.set_will(id.c_str(), will_of(fits.c_str()), &why) && refused.total == 1);
    /* the room of a message in the will buffer is still its own limit, and counts before the connect message is looked at */
    typedef BusPublishCore<HostPort, 512, 120, 4096> RoomyClient;
    HostPort port3; BusTextRefusals refused3;
    RoomyClient core3(port3, "composeio", refused3);
    CHECK(!core3.set_will(id.c_str(), will_of(std::string("\"" + std::string(200, 'x') + "\"").c_str()), &why) && why.code == kBusPublishNoRoom && refused3.total == 1);
    /* the login of a broker address: what esp-mqtt takes out of it (esp_mqtt_client_set_uri in mqtt_client.c) */
    size_t u = 9, pw = 9;
    bus_mqtt_uri_login("mqtt://192.0.2.7:1883", &u, &pw); CHECK(u == 0 && pw == 0);
    bus_mqtt_uri_login("mqtt://user:secret@192.0.2.7:1883", &u, &pw); CHECK(u == 4 && pw == 6);
    bus_mqtt_uri_login("mqtt://user@192.0.2.7", &u, &pw); CHECK(u == 4 && pw == 0);
    bus_mqtt_uri_login("mqtt://user@192.0.2.7:1883", &u, &pw); CHECK(u == 4 && pw == 0);                  /* the colon of a port is not a password's */
    bus_mqtt_uri_login("mqtt://192.0.2.7:1883/x:y@z", &u, &pw); CHECK(u == 0 && pw == 0);
    bus_mqtt_uri_login("mqtt://:pw@192.0.2.7", &u, &pw); CHECK(u == 0 && pw == 2);
    bus_mqtt_uri_login("mqtt://192.0.2.7/path@x", &u, &pw); CHECK(u == 0 && pw == 0);          /* an @ past the authority is not a login */
    bus_mqtt_uri_login("192.0.2.7", &u, &pw); CHECK(u == 0 && pw == 0);
    bus_mqtt_uri_login(nullptr, &u, &pw); CHECK(u == 0 && pw == 0);
}

/* ---- 8. the core is started once the client really started ---- */
static void the_core_is_started_when_the_client_is() {
    HostPort port; BusTextRefusals refused;
    Core core(port, "composeio", refused);
    BusPublishResult why;
    CHECK(core.set_will("iwbox", will_of("{\"state\":\"offline\"}")));
    int calls = 0;
    /* a start that fails: the core is not started, a will may still be set, and a second start tries again */
    CHECK(!core.start_client("iwbox", [&] { calls++; return false; }) && calls == 1 && !core.started());
    CHECK(core.set_will("iwbox", will_of("{\"state\":\"gone\"}"), &why));
    CHECK(core.will().msg && std::string(core.will().msg).find("gone") != std::string::npos);
    /* a start for another client id than the will's is refused before the client is made */
    CHECK(!core.start_client("another", [&] { calls++; return true; }) && calls == 1 && !core.started());
    /* the second start works */
    CHECK(core.start_client("iwbox", [&] { calls++; return true; }) && calls == 2 && core.started());
    /* from then on a will is refused and the one kept stays */
    CHECK(!core.set_will("iwbox", will_of("{\"state\":\"late\"}"), &why) && why.code == kBusPublishWillStarted);
    CHECK(std::string(core.will().msg).find("gone") != std::string::npos);
    /* a second start after a good one answers true and does not bring the client up again */
    CHECK(core.start_client("iwbox", [&] { calls++; return false; }) && calls == 2);
    CHECK(core.start_client("another", [&] { calls++; return false; }) && calls == 2);
    /* a core with no will starts and stays startable on failure the same way */
    HostPort port2; BusTextRefusals refused2;
    Core bare(port2, "composeio", refused2);
    CHECK(!bare.start_client("x", [] { return false; }) && !bare.started() && bare.set_will("x", will_of("{\"state\":\"o\"}")));
}

/* ---- 9. a build with only the will setting: publish() has no room, and says so ---- */
static void publish_with_only_the_will_setting() {
    HostPort port; BusTextRefusals refused;
    BusPublishCore<HostPort, 0, 256> core(port, "composeio", refused);
    BusPublishResult r = core.publish(st());
    CHECK(r.send == BusSend::Refused && r.code == kBusPublishNoRoom && r.say && r.total == 1 && refused.total == 1);
    CHECK(port.lock_calls == 0 && port.sends == 0);
    r = core.publish(st());
    CHECK(r.send == BusSend::Refused && !r.say && r.total == 2 && refused.total == 2);        /* counted, the line once in 10 s */
    port.now += kBusRefusalLogIntervalUs;
    CHECK(core.publish(st()).say && refused.total == 3);
    /* the will works beside it */
    CHECK(core.set_will("iwbox", will_of("{\"state\":\"offline\"}")) && core.will().retain == 1 && core.will().qos == 1);
    /* and the other way: no will setting, a refused will is counted and said too */
    BusPublishCore<HostPort, 512, 0> nowill(port, "composeio", refused);
    BusPublishResult why;
    const uint32_t before = refused.total;
    port.now += kBusRefusalLogIntervalUs;
    CHECK(!nowill.set_will("iwbox", will_of("{\"state\":\"offline\"}"), &why) && why.code == kBusPublishNoRoom && why.say && refused.total == before + 1);
}

/* ---- 10. what the board writes, read by the board: the reader takes the message's own src, type, ns and scope ----
 * A value or data that holds a "src", "type", "ns", "scope" or "val" of its own must not be taken for the message's.  The
 * messages are written by the board's builders (publish and the two state builders) and by Python (the generated
 * kBusReadCases, in four key orders), and read by bus_mqtt_read, the step handle_data calls. */
namespace {
struct ReadRig {
    BusTextRefusals refused;
    BusEventT<1026>* ev = new BusEventT<1026>;
    ~ReadRig() { delete ev; }
    BusReadResult r;
    BusHeadResult head;
    const char* topic = "a/b";                         /* no scope in the topic: the payload's is read */
    void read(const std::string& text, const char* own) {
        const BusHeadIn in = { text.c_str(), topic, (int)strlen(topic), own, "" };
        bus_mqtt_read<1026>(in, refused, 1000000, *ev, r);
        bus_head_decide(in, refused, 1000000, head);
    }
    bool on() const { return r.go == BusHeadGo::GoOn; }
};
}

static void the_board_reads_what_the_board_writes() {
    /* values and data with envelope keys of their own */
    const char* nested[] = {
        "{\"src\":\"box-9\"}", "{\"src\":\"box-9\",\"type\":\"event\",\"ns\":\"z/z\",\"scope\":\"local\",\"val\":1}",
        "[{\"src\":\"box-9\"},[{\"type\":\"event\"}]]", "{\"a\":{\"b\":{\"src\":\"box-9\",\"ns\":\"z/z\"}}}",
        "{\"k\":\"{\\\"src\\\":\\\"box-9\\\"}\",\"s\":\"}\"}", "{\"scope\":\"local\"}", "{\"type\":\"event\"}", "{\"ns\":\"z/z\"}",
    };
    for (const char* v : nested) {
        BusPublish m;
        m.ns = "a/b"; m.val_json = v;
        char out[1024];
        const int n = bus_mqtt_publish_text(out, sizeof out, m, "box-1", 3);
        CHECK(n > 0);
        ReadRig g;
        g.read(out, "box-9");                               /* another board: the message is not its own */
        const bool ok = g.on() && g.head.go == BusHeadGo::GoOn && g.head.type == BusMessageType::State && !strcmp(g.head.scope, "global") &&
                        !strcmp(g.ev->ns, "a/b") && g.ev->kind == BusEventT<1026>::Kind::String && !strcmp(g.ev->str, v);
        if (!ok) printf("  not read as written: %s\n", out);
        CHECK(ok);
        ReadRig own;
        own.read(out, "box-1");                             /* the sender itself: its own echo, dropped and not counted */
        CHECK(!own.on() && !own.r.refused && own.refused.total == 0);
        ReadRig usb;
        usb.read(out, "usb");                               /* the id of nobody: a value's src must not stand for the sender */
        CHECK(usb.on());
        /* the same value through the string state builder, as a text */
        char s2[1024];
        const int k = bus_mqtt_state_text(s2, sizeof s2, "a/b", v, "box-1", 4);
        CHECK(k > 0);
        ReadRig t;
        t.read(s2, "box-9");
        CHECK(t.on() && t.head.type == BusMessageType::State && !strcmp(t.ev->str, v) && !strcmp(t.ev->ns, "a/b"));
        ReadRig t1;
        t1.read(s2, "box-1");
        CHECK(!t1.on() && t1.refused.total == 0);
    }
    /* an event whose data holds a type of state, a src and a ns: still an event, dropped as one, and never a state of box-9 */
    const char* data[] = { "{\"type\":\"state\",\"src\":\"box-9\",\"ns\":\"z/z\",\"scope\":\"local\",\"val\":2}", "{\"x\":[{\"type\":\"state\"}]}" };
    for (const char* d : data) {
        BusPublish m;
        m.ns = "a/b"; m.type = BusMessageType::Event; m.evt = "e"; m.data_json = d;
        char out[1024];
        CHECK(bus_mqtt_publish_text(out, sizeof out, m, "box-1", 5) > 0);
        ReadRig g;
        g.read(out, "box-9");
        CHECK(!g.on() && !g.r.refused && g.refused.total == 0);       /* an event: not read by this board, and not counted */
        CHECK(g.head.go == BusHeadGo::Drop && !g.head.refused);
    }
    /* a state with data inside: a state carries val, but a text with data that holds a src is read the same */
    {
        ReadRig g;
        g.read("{\"ns\":\"a/b\",\"type\":\"state\",\"src\":\"box-1\",\"scope\":\"global\",\"seq\":1,\"val\":3,\"data\":{\"src\":\"box-9\",\"type\":\"event\"}}", "box-9");
        CHECK(g.on() && g.ev->kind == BusEventT<1026>::Kind::Number && g.ev->num == 3);
    }
}

static void the_board_reads_what_python_writes() {
    CHECK(kBusReadCaseCount > 100);
    int went_on = 0, dropped = 0;
    for (int i = 0; i < kBusReadCaseCount; i++) {
        const BusReadCase& c = kBusReadCases[i];
        const bool kind_ok = c.type == nullptr || !strcmp(c.type, "state") || !strcmp(c.type, "heartbeat");
        /* whoever the reader is, but the sender itself */
        ReadRig g;
        g.read(c.text, "nobody");
        if (c.type && !kind_ok) {
            CHECK(!g.on() && !g.r.refused && g.head.go == BusHeadGo::Drop);
            dropped++;
        } else {
            const BusMessageType want = c.type && !strcmp(c.type, "heartbeat") ? BusMessageType::Heartbeat : BusMessageType::State;
            const bool ok = g.head.go == BusHeadGo::GoOn && g.head.type == want && !strcmp(g.head.scope, c.scope ? c.scope : "") && !g.head.refused;
            if (!ok) printf("  case %d: not read as Python reads it: %s\n", i, c.text);
            CHECK(ok);
            went_on++;
            if (c.ns && c.val_kind != 0 && g.on()) {
                CHECK(!strcmp(g.ev->ns, c.ns));
                if (c.val_kind == 1) CHECK(g.ev->kind == BusEventT<1026>::Kind::String && !strcmp(g.ev->str, c.val_text));
                if (c.val_kind == 2) CHECK(g.ev->kind == BusEventT<1026>::Kind::String && !strcmp(g.ev->str, c.val_text));
            }
        }
        /* the sender it names is the sender: its own echo is dropped, and the src inside a value is nobody's */
        if (c.src && kind_ok) {
            ReadRig own;
            own.read(c.text, c.src);
            CHECK(own.head.go == BusHeadGo::Drop && !own.head.refused);
            ReadRig other;
            other.read(c.text, "box-9");
            CHECK(strcmp(c.src, "box-9") == 0 ? other.head.go == BusHeadGo::Drop : other.head.go == BusHeadGo::GoOn);
        }
    }
    CHECK(went_on > 50 && dropped > 20);
}

int main() {
    corpus_messages();
    one_writer_of_the_envelope();
    recogniser_against_python();
    rules();
    answers_and_counts();
    edge_of_the_buffer();
    cap_zero();
    the_will();
    will_edge();
    a_refused_will_leaves_the_first_alone();
    a_broken_message_is_refused_before_the_connection();
    before_start_the_size_is_measured_with_the_id_of_the_will();
    a_will_that_does_not_fit_the_connect_message();
    the_core_is_started_when_the_client_is();
    publish_with_only_the_will_setting();
    the_board_reads_what_the_board_writes();
    the_board_reads_what_python_writes();
    printf("%d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
