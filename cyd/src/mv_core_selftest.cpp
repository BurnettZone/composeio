/* Host test of the camera picture logic (env native_mv_core).  Exit 0 = all pass.
 * Addresses are built from their parts so that no whole private address stands in this file. */
#include "mv_core.h"

#include <cstdio>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

static std::string ip(int a, int b, int c, int d) {
    char t[32];
    snprintf(t, sizeof t, "%d.%d.%d.%d", a, b, c, d);
    return t;
}

/* ---- text builders ---- */
static std::string media1(const std::string& variants, const char* live = "true", const char* schema = "composeio.media/1") {
    return std::string("{\"schema\":\"") + schema + "\",\"live\":" + live + ",\"variants\":[" + variants + "],\"updated_at\":1798148400.0}";
}
static std::string var(const char* id, const char* codec, int w, int h, const char* fps, long maxb, const std::string& transport) {
    char b[700];
    snprintf(b, sizeof b, "{\"id\":\"%s\",\"codec\":\"%s\",\"width\":%d,\"height\":%d,\"max_fps\":%s,\"max_frame_bytes\":%ld,\"transport\":%s}",
             id, codec, w, h, fps, maxb, transport.c_str());
    return b;
}
static std::string http(const std::string& url) { return "{\"kind\":\"http-mjpeg\",\"url\":\"" + url + "\"}"; }
static std::string bus(const char* lane) { return std::string("{\"kind\":\"bus\",\"lane\":\"") + lane + "\"}"; }
static std::string hv(const char* id, const std::string& url, int w = 360, int h = 360, const char* fps = "12", long maxb = 40000) {
    return var(id, "jpeg", w, h, fps, maxb, http(url));
}
static std::string home_url(const char* tail = "/feeds/round.mjpeg") { return "http://" + ip(192, 168, 7, 20) + ":8090" + tail; }

static const MvEnvelope kHttp360 = {360, 360, 48000, true, false};
static const MvEnvelope kBoth = {1280, 1024, 0, true, true};

static MvDescStatus parse(const std::string& t, const MvEnvelope& e, MvDescriptor& d) { return mv_desc_parse(t.c_str(), t.size(), e, d); }
static MvDescStatus st(const std::string& t, const MvEnvelope& e = kHttp360) { MvDescriptor d; return parse(t, e, d); }

static const char* kGolden =
    "{\"schema\":\"composeio.media/1\",\"live\":true,\"variants\":[{\"id\":\"v640\",\"codec\":\"jpeg\",\"width\":640,\"height\":480,"
    "\"max_fps\":30,\"max_frame_bytes\":65536,\"transport\":{\"kind\":\"bus\",\"lane\":\"camera\"}},{\"id\":\"mjpeg\",\"codec\":\"jpeg\","
    "\"width\":1280,\"height\":720,\"max_fps\":15,\"max_frame_bytes\":262144,\"transport\":{\"kind\":\"http-mjpeg\","
    "\"url\":\"http://porch-cam.local:8080/stream.mjpg\"}}],\"updated_at\":1798148400.0}";

static void test_golden_and_choice() {
    MvDescriptor d;
    CHECK(strlen(kGolden) == 391);
    /* the bus variant only when a lane transport is built; the larger picture wins when it fits */
    CHECK(mv_desc_parse(kGolden, {640, 480, 65536, false, true}, d) == MvDescStatus::Ok && d.kind == MvKind::Bus);
    CHECK(!strcmp(d.variant, "v640") && !strcmp(d.lane, "camera") && d.width == 640 && d.height == 480 && d.rate == 30.0f);
    CHECK(d.max_frame_bytes == 65536 && d.live && d.supported && d.url[0] == '\0');
    CHECK(mv_desc_parse(kGolden, {640, 480, 65536, true, false}, d) == MvDescStatus::Unsupported && !d.supported);   /* nothing fits */
    CHECK(mv_desc_parse(kGolden, {1280, 720, 262144, true, false}, d) == MvDescStatus::Ok && d.kind == MvKind::Http);
    CHECK(!strcmp(d.variant, "mjpeg") && d.numeric == false && d.port == 8080 && d.host_len == 15);
    char host[64];
    CHECK(mv_desc_host(d, host, sizeof host) && !strcmp(host, "porch-cam.local") && !mv_desc_host(d, host, 15));
    CHECK(mv_desc_parse(kGolden, {1280, 720, 262144, true, true}, d) == MvDescStatus::Ok && !strcmp(d.variant, "mjpeg"));   /* 921,600 pixels beat 307,200 */
    CHECK(!strcmp(d.url + d.path_off, "/stream.mjpg"));
}

static void test_choice_rules() {
    MvDescriptor d;
    /* largest area, then highest max_fps, then the earliest */
    CHECK(parse(media1(hv("small", home_url(), 200, 200) + "," + hv("big", home_url(), 360, 360) + "," + hv("mid", home_url(), 300, 300)), kHttp360, d) == MvDescStatus::Ok);
    CHECK(!strcmp(d.variant, "big"));
    CHECK(parse(media1(hv("slow", home_url(), 360, 360, "10") + "," + hv("fast", home_url(), 360, 360, "24.5")), kHttp360, d) == MvDescStatus::Ok && !strcmp(d.variant, "fast"));
    CHECK(parse(media1(hv("one", home_url(), 360, 360, "12") + "," + hv("two", home_url(), 360, 360, "12.0")), kHttp360, d) == MvDescStatus::Ok && !strcmp(d.variant, "one"));
    CHECK(parse(media1(hv("a", home_url(), 360, 200) + "," + hv("b", home_url(), 200, 360, "30")), kHttp360, d) == MvDescStatus::Ok && !strcmp(d.variant, "b"));   /* equal area: the rate */
    /* the envelope is the caller's */
    CHECK(parse(media1(hv("big", home_url(), 360, 360) + "," + hv("small", home_url(), 200, 200)), {300, 300, 48000, true, false}, d) == MvDescStatus::Ok && !strcmp(d.variant, "small"));
    CHECK(parse(media1(hv("big", home_url(), 360, 360, "12", 48001) + "," + hv("small", home_url(), 200, 200, "12", 48000)), kHttp360, d) == MvDescStatus::Ok && !strcmp(d.variant, "small"));
    CHECK(parse(media1(hv("a", home_url(), 361, 360)), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(hv("a", home_url(), 360, 361)), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(hv("a", home_url(), 360, 360, "12", 48001)), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(hv("a", home_url(), 360, 360, "12", 16777216)), {360, 360, 0, true, false}, d) == MvDescStatus::Ok);   /* 0: the ceiling */
    CHECK(parse(media1(hv("a", home_url(), 4, 4, "12", 100)), kHttp360, d) == MvDescStatus::Ok);                              /* no smallest picture */
    /* a codec or a transport that is not built is not chosen, whatever its size */
    CHECK(parse(media1(var("h", "h264", 360, 360, "12", 1000, http(home_url()))), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(var("r", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"rtsp\",\"url\":\"rtsp://camera.local/r\"}")), kBoth, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(var("b", "jpeg", 360, 360, "12", 1000, bus("cam"))), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(var("b", "jpeg", 360, 360, "12", 1000, bus("cam"))), kBoth, d) == MvDescStatus::Ok && d.kind == MvKind::Bus);
    CHECK(parse(media1(var("b", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"bus\",\"lane\":\"cam\",\"broker\":\"broker.local:1883\"}")), kBoth, d) == MvDescStatus::Ok);
    CHECK(parse(media1(hv("a", home_url())), {360, 360, 48000, false, true}, d) == MvDescStatus::Unsupported);
}

static void test_addresses_are_dropped_before_the_choice() {
    MvDescriptor d;
    const std::string pub = "http://" + ip(8, 8, 8, 8) + "/f";
    /* the larger picture at a public address does not beat the smaller one at a home address */
    CHECK(parse(media1(hv("big", pub, 360, 360) + "," + hv("small", home_url(), 200, 200)), kHttp360, d) == MvDescStatus::Ok && !strcmp(d.variant, "small"));
    CHECK(parse(media1(hv("a", pub)), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(hv("a", "https://" + ip(10, 0, 0, 5) + "/f")), kHttp360, d) == MvDescStatus::Unsupported);                   /* https never plays */
    CHECK(parse(media1(hv("a", "http://printer.example/f")), kHttp360, d) == MvDescStatus::Unsupported);                              /* a name that is not .local */
    CHECK(parse(media1(hv("a", "http://" + ip(10, 0, 0, 5))), kHttp360, d) == MvDescStatus::Unsupported);                           /* no path */
    CHECK(parse(media1(hv("a", "http://" + ip(10, 0, 0, 5) + ":0/f")), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(hv("a", "http://010.0.0.5/f")), kHttp360, d) == MvDescStatus::Unsupported);                                    /* leading zero */
    CHECK(parse(media1(hv("a", "http://" + ip(10, 0, 0, 5) + "/a@b")), kHttp360, d) == MvDescStatus::Unsupported);
    CHECK(parse(media1(hv("a", "http://cam.local/f")), kHttp360, d) == MvDescStatus::Ok && !d.numeric && d.host_len == 9);
    CHECK(parse(media1(hv("a", "http://" + ip(169, 254, 1, 1) + "/f")), kHttp360, d) == MvDescStatus::Ok && d.numeric);
    CHECK(parse(media1(hv("a", "http://" + ip(172, 16, 0, 1) + ":65535/f?x=1")), kHttp360, d) == MvDescStatus::Ok && d.port == 65535 && !strcmp(d.url + d.path_off, "/f?x=1"));
    CHECK(parse(media1(hv("a", "http://" + ip(172, 32, 0, 1) + "/f")), kHttp360, d) == MvDescStatus::Unsupported);
}

static void test_gone_and_limits() {
    MvDescriptor d;
    CHECK(mv_desc_parse(nullptr, kHttp360, d) == MvDescStatus::Gone);
    CHECK(st("") == MvDescStatus::Gone);
    CHECK(st(" \t\r\n") == MvDescStatus::Gone);
    CHECK(st("null") == MvDescStatus::Gone);
    CHECK(st(" null\n") == MvDescStatus::Gone);
    CHECK(st("{}") == MvDescStatus::Gone);
    CHECK(st(" { \n } ") == MvDescStatus::Gone);
    /* white space is the four JSON characters and no other: not a vertical tab, a form feed or a no-break space */
    CHECK(st("\x0b" "null") == MvDescStatus::Bad);
    CHECK(st("null\x0c") == MvDescStatus::Bad);
    CHECK(st("{\x0b}") == MvDescStatus::Bad);
    CHECK(st("\x0c") == MvDescStatus::Bad);
    CHECK(st("\xc2\xa0") == MvDescStatus::Bad);
    CHECK(st("{\xc2\xa0}") == MvDescStatus::Bad);
    CHECK(st("\xe2\x80\xa8null") == MvDescStatus::Bad);
    CHECK(st("\xef\xbb\xbf{}") == MvDescStatus::Bad);
    CHECK(st("nullx") == MvDescStatus::Bad);
    CHECK(st("null null") == MvDescStatus::Bad);
    CHECK(st("{} x") == MvDescStatus::Bad);
    CHECK(st("[]") == MvDescStatus::Bad);
    CHECK(st("{}{}") == MvDescStatus::Bad);
    CHECK(st("0") == MvDescStatus::Bad);
    CHECK(st("\"x\"") == MvDescStatus::Bad);
    CHECK(st("{\"url\":\"x\",\"format\":\"mjpeg-http\",\"width\":360,\"height\":360,\"rate\":10}") == MvDescStatus::Bad);   /* the first draft's flat shape */
    /* the text limit: 1024 bytes are read, 1025 are Unsupported (even when they are not JSON) */
    std::string g = kGolden;
    CHECK(st(g + std::string(1024 - g.size(), ' '), {1280, 720, 262144, true, false}) == MvDescStatus::Ok);
    CHECK(st(g + std::string(1025 - g.size(), ' '), {1280, 720, 262144, true, false}) == MvDescStatus::Unsupported);
    CHECK(st(std::string(2000, 'x')) == MvDescStatus::Unsupported);
    CHECK(st(std::string(1025, ' ')) == MvDescStatus::Unsupported);
    /* a NUL inside the text, text that is not UTF-8 */
    std::string n = g;
    n[10] = '\0';
    CHECK(st(n, {1280, 720, 262144, true, false}) == MvDescStatus::Bad);
    CHECK(st(g + std::string("\0", 1) + "x", {1280, 720, 262144, true, false}) == MvDescStatus::Bad);
    std::string u = g;
    u.insert(10, "\xff");
    CHECK(st(u, {1280, 720, 262144, true, false}) == MvDescStatus::Bad);
    CHECK(st(std::string("\xef\xbb\xbf") + g, {1280, 720, 262144, true, false}) == MvDescStatus::Bad);   /* a byte order mark is not white space */
    /* every proper prefix of a good text is cut: Bad, or Gone when nothing but white space is left */
    bool all = true;
    for (size_t k = 0; k < g.size(); ++k) {
        const MvDescStatus s = st(g.substr(0, k), {1280, 720, 262144, true, true});
        if (s != (k == 0 ? MvDescStatus::Gone : MvDescStatus::Bad)) { printf("prefix %zu gives %d\n", k, (int)s); all = false; }
    }
    CHECK(all);
}

static void test_schema_first() {
    const std::string v = hv("a", home_url());
    /* a schema that is not composeio.media/1 is Unsupported, whatever else the text holds, wherever it stands */
    CHECK(st(media1(v, "true", "composeio.media/2")) == MvDescStatus::Unsupported);
    CHECK(st("{\"schema\":\"composeio.media/2\"}") == MvDescStatus::Unsupported);
    CHECK(st("{\"schema\":\"composeio.media/2\",\"extra\":[1,2,{\"a\":null}]}") == MvDescStatus::Unsupported);
    CHECK(st("{\"variants\":5,\"updated_at\":\"x\",\"live\":3,\"schema\":\"other\"}") == MvDescStatus::Unsupported);   /* schema last */
    CHECK(st("{\"live\":true,\"schema\":\"\"}") == MvDescStatus::Unsupported);
    CHECK(st("{\"schema\":5}") == MvDescStatus::Unsupported);
    CHECK(st("{\"schema\":null,\"a\":1}") == MvDescStatus::Unsupported);
    CHECK(st("{\"schema\":{\"x\":[]}}") == MvDescStatus::Unsupported);
    CHECK(st("{\"schema\":\"composeio.media/1x\"}") == MvDescStatus::Bad == false);
    CHECK(st("{\"schema\":\"Composeio.media/1\",\"live\":0}") == MvDescStatus::Unsupported);
    CHECK(st("{\"s\\u0063hema\":\"x\"}") == MvDescStatus::Unsupported);                                             /* an escaped key is the key */
    /* a surrogate escape on its own cannot be written out by Python, so it refuses the text, in a value and in a key */
    CHECK(st("{\"schema\":\"\\ud800\"}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":\"\\udc00\"}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":\"\\ud800x\"}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":\"\\ud800\\u0041\"}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"\\ud800\":1}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":\"\\ud83d\\ude00\"}") == MvDescStatus::Unsupported);              /* a pair is one character */
    /* the text must still be whole JSON, with no repeated key */
    CHECK(st("{\"schema\":\"x\"") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\"} {") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"schema\":\"composeio.media/1\"}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":{\"b\":1,\"b\":2}}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":{\"b\":1,\"\\u0062\":2}}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":{\"b\":1},\"c\":{\"b\":2}}") == MvDescStatus::Unsupported);                 /* the same key in two objects */
    CHECK(st("{\"schema\":\"x\",\"a\":01}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":\"\x01\"}") == MvDescStatus::Bad);
    CHECK(st("{\"schema\":\"x\",\"a\":\"\\q\"}") == MvDescStatus::Bad);
    /* no schema at all */
    CHECK(st("{\"live\":true}") == MvDescStatus::Bad);
    std::string no_schema = "{\"live\":true,\"variants\":[" + v + "],\"updated_at\":1.0}";
    CHECK(st(no_schema) == MvDescStatus::Bad);
    /* nesting: the description's own is 4; the limit is kMvJsonDepth */
    std::string deep = "{\"schema\":\"x\",\"a\":" + std::string(kMvJsonDepth - 1, '[') + std::string(kMvJsonDepth - 1, ']') + "}";
    CHECK(st(deep) == MvDescStatus::Unsupported);
    deep = "{\"schema\":\"x\",\"a\":" + std::string(kMvJsonDepth, '[') + std::string(kMvJsonDepth, ']') + "}";
    CHECK(st(deep) == MvDescStatus::Bad);
}

static void test_strict_description() {
    const std::string v = hv("a", home_url());
    MvDescriptor d;
    CHECK(st(media1(v)) == MvDescStatus::Ok);
    CHECK(parse(media1(v, "false"), kHttp360, d) == MvDescStatus::Ok && !d.live);                                  /* stopped: still a description */
    CHECK(st(media1(v, "0")) == MvDescStatus::Bad);
    CHECK(st(media1(v, "1")) == MvDescStatus::Bad);
    CHECK(st(media1(v, "\"true\"")) == MvDescStatus::Bad);
    CHECK(st(media1(v, "null")) == MvDescStatus::Bad);
    /* the four keys, each once, no others */
    const std::string tail = ",\"updated_at\":1.0}";
    const std::string head = "{\"schema\":\"composeio.media/1\",";
    CHECK(st(head + "\"variants\":[" + v + "]" + tail) == MvDescStatus::Bad);                                      /* no live */
    CHECK(st(head + "\"live\":true" + tail) == MvDescStatus::Bad);                                                 /* no variants */
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]}") == MvDescStatus::Bad);                              /* no updated_at */
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "],\"updated_at\":1.0,\"password\":\"x\"}") == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"live\":true,\"variants\":[" + v + "]" + tail) == MvDescStatus::Bad);
    CHECK(st(head + "\"l\\u0069ve\":true,\"variants\":[" + v + "]" + tail) == MvDescStatus::Ok);                 /* an escaped key is the key */
    CHECK(st(head + "\"live\":true,\"variants\":[]" + tail) == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"variants\":{}" + tail) == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]" + ",\"updated_at\":-1}") == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]" + ",\"updated_at\":-0.0}") == MvDescStatus::Ok);
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]" + ",\"updated_at\":\"1\"}") == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]" + ",\"updated_at\":NaN}") == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]" + ",\"updated_at\":1e999}") == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]" + ",\"updated_at\":true}") == MvDescStatus::Bad);
    CHECK(st(head + "\"live\":true,\"variants\":[" + v + "]" + ",\"updated_at\":1e308}") == MvDescStatus::Ok);
    /* variants: 1 to 8, unique ids, whole objects */
    /* the largest description the text limit leaves room for: eight of the shortest variants (a little over 1,000 bytes) */
    std::string eight, ninth;
    for (int i = 0; i < 9; ++i) {
        const std::string one = var((std::string("v") + (char)('0' + i)).c_str(), "jpeg", 1, 1, "1", 1, bus("a"));
        (i < 8 ? eight : ninth) += (i ? "," : "") + one;
    }
    const std::string small_head = "{\"schema\":\"composeio.media/1\",\"live\":true,\"variants\":[", small_tail = "],\"updated_at\":0}";
    CHECK((small_head + eight + small_tail).size() <= kMvDescMax);
    CHECK(st(small_head + eight + small_tail, kBoth) == MvDescStatus::Ok);
    CHECK((small_head + eight + "," + ninth + small_tail).size() > kMvDescMax);
    CHECK(st(small_head + eight + "," + ninth + small_tail, kBoth) == MvDescStatus::Unsupported);   /* nine variants do not fit the text limit */
    CHECK(st(media1(v + "," + v)) == MvDescStatus::Bad);                                                           /* the same id twice */
    CHECK(st(media1(v + ",{\"id\":\"b\"}")) == MvDescStatus::Bad);                                                 /* one broken variant beside a good one */
    CHECK(st(media1(v + ",5")) == MvDescStatus::Bad);
    CHECK(st(media1(v + "," + hv("b", home_url()).replace(0, 1, "{\"extra\":1,"))) == MvDescStatus::Bad);
    /* ids and numbers */
    CHECK(st(media1(hv("Big", home_url()))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("1a", home_url()))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("", home_url()))) == MvDescStatus::Bad);
    CHECK(st(media1(hv(std::string(32, 'a').c_str(), home_url()))) == MvDescStatus::Ok);
    CHECK(st(media1(hv(std::string(33, 'a').c_str(), home_url()))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 0, 360))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 360, 0))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 16385, 360)), {16384, 16384, 0, true, false}) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 16384, 16384)), {16384, 16384, 0, true, false}) == MvDescStatus::Ok);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "0"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "-1"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "240"))) == MvDescStatus::Ok);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "240.5"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "0.001"))) == MvDescStatus::Ok);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "\"12\""))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "1e2"))) == MvDescStatus::Ok);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "Infinity"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "12", 0))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url(), 360, 360, "12", 16777217)), {360, 360, 0, true, false}) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url()).replace(hv("a", home_url()).find("360"), 3, "360.0"))) == MvDescStatus::Bad);   /* 360.0 is not an integer */
    CHECK(st(media1(hv("a", home_url()).replace(hv("a", home_url()).find("360"), 3, "3.6e2"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url()).replace(hv("a", home_url()).find("360"), 3, "-360"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url()).replace(hv("a", home_url()).find("360"), 3, "0360"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", home_url()).replace(hv("a", home_url()).find("360"), 3, "true"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "png", 360, 360, "12", 1000, http(home_url())))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "JPEG", 360, 360, "12", 1000, http(home_url())))) == MvDescStatus::Bad);
    /* a transport: its kind and its keys */
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"ftp\",\"url\":\"ftp://x/y\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"bus\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"bus\",\"lane\":\"Cam\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"bus\",\"lane\":\"cam\",\"url\":\"http://x/\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"bus\",\"lane\":\"cam\",\"broker\":\"user@host\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"bus\",\"lane\":\"cam\",\"broker\":\"host:70000\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"bus\",\"lane\":\"cam\",\"broker\":\"host:\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"http-mjpeg\",\"url\":\"http://cam.local/x\",\"lane\":\"cam\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"url\":\"http://cam.local/x\"}"))) == MvDescStatus::Bad);
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"rtsp\",\"url\":\"http://cam.local/x\"}"))) == MvDescStatus::Bad);   /* the scheme is of the kind */
    CHECK(st(media1(var("a", "jpeg", 360, 360, "12", 1000, "{\"kind\":\"http-mjpeg\",\"url\":\"rtsp://cam.local/x\"}"))) == MvDescStatus::Bad);
    /* a url: login, fragment, secret keys, length, scheme, host, port */
    CHECK(st(media1(hv("a", "http://user:pw@cam.local/x"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x#f"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x?token=1"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x?a=1&PassWord=1"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x?%75ser=1"))) == MvDescStatus::Bad);                                 /* percent-encoded */
    CHECK(st(media1(hv("a", "http://cam.local/x?a+b&key"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x?monkey=1&keys=2&a=key"))) == MvDescStatus::Ok);                    /* a value is not a key */
    CHECK(st(media1(hv("a", "ftp://cam.local/x"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http:///x"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local:99999/x"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local:8x/x"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "HTTP://cam.local/x"))) == MvDescStatus::Unsupported);                                 /* read, then dropped */
    CHECK(st(media1(hv("a", "http://cam.example/x"))) == MvDescStatus::Unsupported);
    CHECK(st(media1(hv("a", "http://[::1]/x"))) == MvDescStatus::Unsupported);
    CHECK(st(media1(hv("a", "http://[::1/x"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://[1.2.3.4]/x"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/" + std::string(495, 'a')))) == MvDescStatus::Ok);                    /* 512 characters */
    CHECK(st(media1(hv("a", "http://cam.local/" + std::string(496, 'a')))) == MvDescStatus::Bad);                   /* 513 */
    /* text values: escapes are read, control characters and bad escapes refuse the whole */
    CHECK(st(media1(hv("a", home_url()).replace(hv("a", home_url()).find("\"a\""), 3, "\"\\u0061\""))) == MvDescStatus::Ok);
    CHECK(st(media1(hv("a", "http://cam.local/x\\u0001"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x\\u007f"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x\\u0085"))) == MvDescStatus::Bad);
    CHECK(st(media1(hv("a", "http://cam.local/x\\ud800"))) == MvDescStatus::Bad);                                  /* a lone surrogate */
    CHECK(st(media1(hv("a", "http://cam.local/x\\u00e9"))) == MvDescStatus::Unsupported);                          /* read, then dropped: not ASCII */
    CHECK(st(media1(hv("a", "http://cam.local/x\\n"))) == MvDescStatus::Bad);
}


/* ---- the keeper and the stored copy ---- */
static std::string feed(const char* id = "a", const char* tail = "/feeds/round.mjpeg", const char* live = "true", const char* updated = "1798148400.0") {
    std::string t = media1(hv(id, home_url(tail)), live);
    const size_t at = t.find("1798148400.0");
    return t.replace(at, 12, updated);
}
static MvLockOps g_ops;
static std::mutex g_mu;
static void lk(void*) { g_mu.lock(); }
static void ul(void*) { g_mu.unlock(); }

static void test_keeper() {
    MvDescKeeper k(kHttp360);
    MvDescriptor d;
    uint32_t gen = 0;
    CHECK(!k.present() && !k.supported() && !k.running() && !k.snapshot(d, gen));
    CHECK(k.on_bus(feed().c_str()) == MvDescEvent::Changed);
    CHECK(k.present() && k.supported() && k.running() && k.snapshot(d, gen) && gen == 1 && !strcmp(d.variant, "a"));
    /* a new updated_at alone changes nothing; a new max_fps is kept without a restart */
    CHECK(k.on_bus(feed("a", "/feeds/round.mjpeg", "true", "1798148405.5").c_str()) == MvDescEvent::Same);
    CHECK(k.generation() == 1 && k.changes() == 1);
    std::string fast = feed();
    fast.replace(fast.find("\"max_fps\":12"), 12, "\"max_fps\":15");
    CHECK(k.on_bus(fast.c_str()) == MvDescEvent::Same && k.snapshot(d, gen) && d.rate == 15.0f && gen == 1);
    /* a new address, a new variant: a new stream */
    CHECK(k.on_bus(feed("a", "/other.mjpeg").c_str()) == MvDescEvent::Changed && k.generation() == 2);
    CHECK(k.on_bus(feed("b", "/other.mjpeg").c_str()) == MvDescEvent::Changed && k.generation() == 3);
    /* refused: what was there stays, and the refusals are counted */
    CHECK(k.on_bus("{\"schema\":\"composeio.media/1\"}") == MvDescEvent::Bad && k.bad_count() == 1);
    CHECK(k.on_bus(feed("b", "/other.mjpeg", "1").c_str()) == MvDescEvent::Bad && k.bad_count() == 2);
    CHECK(k.snapshot(d, gen) && !strcmp(d.variant, "b") && gen == 3 && k.running());
    /* live false is an event of its own: nothing is to run; true starts it again */
    CHECK(k.on_bus(feed("b", "/other.mjpeg", "false").c_str()) == MvDescEvent::Stopped);
    CHECK(k.present() && k.supported() && !k.running() && k.generation() == 4);
    CHECK(k.on_bus(feed("b", "/other.mjpeg", "false", "5.0").c_str()) == MvDescEvent::Same && k.generation() == 4);
    CHECK(k.on_bus(feed("b", "/other.mjpeg", "true").c_str()) == MvDescEvent::Resumed && k.running() && k.generation() == 5);
    CHECK(k.on_bus(feed("c", "/other.mjpeg", "false").c_str()) == MvDescEvent::Stopped && !k.running());     /* a new stream, stopped */
    CHECK(k.on_bus(feed("d", "/other.mjpeg", "true").c_str()) == MvDescEvent::Changed && k.running());
    /* not playable: UNSUPPORTED, once */
    CHECK(k.on_bus(media1(hv("a", "http://" + ip(8, 8, 8, 8) + "/f")).c_str()) == MvDescEvent::Unsupported);
    CHECK(k.present() && !k.supported() && !k.running());
    const uint32_t g = k.generation();
    CHECK(k.on_bus("{\"schema\":\"composeio.media/2\"}") == MvDescEvent::Same && k.generation() == g);
    /* withdrawn */
    CHECK(k.on_bus("") == MvDescEvent::Gone && !k.present() && k.generation() == g + 1);
    CHECK(k.on_bus("null") == MvDescEvent::Same && k.on_bus("{}") == MvDescEvent::Same && k.generation() == g + 1);
    CHECK(k.on_bus(nullptr) == MvDescEvent::Same);
}

static void test_stored_copy() {
    uint8_t buf[kMvStoreMax];
    MvDescriptor d, back;
    bool present = false;
    CHECK(mv_desc_parse(feed().c_str(), kHttp360, d) == MvDescStatus::Ok);
    size_t n = mv_desc_pack(&d, buf, sizeof buf);
    CHECK(n > 9 && n <= kMvStoreMax && mv_desc_pack(&d, buf, n - 1) == 0);
    CHECK(mv_desc_unpack(buf, n, kHttp360, back, &present) && present && mv_desc_same_feed(d, back) && back.live && back.rate == d.rate);
    CHECK(back.port == d.port && back.host_len == d.host_len && back.path_off == d.path_off && back.numeric == d.numeric);
    /* a bus stream, a stopped one, none, and one nothing can play */
    CHECK(mv_desc_parse(media1(var("b", "jpeg", 360, 360, "12.5", 1000, bus("cam")), "false").c_str(), kBoth, d) == MvDescStatus::Ok);
    n = mv_desc_pack(&d, buf, sizeof buf);
    CHECK(mv_desc_unpack(buf, n, kBoth, back, &present) && present && back.kind == MvKind::Bus && !strcmp(back.lane, "cam") && !back.live && back.rate == 12.5f);
    CHECK(!mv_desc_unpack(buf, n, kHttp360, back, &present) && !present);                      /* this build cannot play a bus stream */
    n = mv_desc_pack(nullptr, buf, sizeof buf);
    CHECK(n == 9 && mv_desc_unpack(buf, n, kHttp360, back, &present) && !present);
    MvDescriptor unsupported;
    n = mv_desc_pack(&unsupported, buf, sizeof buf);
    CHECK(n == 9 && mv_desc_unpack(buf, n, kHttp360, back, &present) && present && !back.supported);
    /* a url with a quote in it is written and read back */
    CHECK(mv_desc_parse(media1(hv("a", "http://cam.local/a\\\"b")).c_str(), kHttp360, d) == MvDescStatus::Ok && strchr(d.url, '"'));
    n = mv_desc_pack(&d, buf, sizeof buf);
    CHECK(mv_desc_unpack(buf, n, kHttp360, back, &present) && !strcmp(back.url, d.url));
    /* damage: every byte changed, every cut, a larger envelope than the build's */
    CHECK(mv_desc_parse(feed().c_str(), kHttp360, d) == MvDescStatus::Ok);
    n = mv_desc_pack(&d, buf, sizeof buf);
    bool all = true;
    for (size_t i = 0; i < n; ++i) {
        uint8_t c[kMvStoreMax];
        memcpy(c, buf, n);
        c[i] ^= 0x5A;
        if (mv_desc_unpack(c, n, kHttp360, back, &present)) all = false;
        if (mv_desc_unpack(buf, i, kHttp360, back, &present)) all = false;
    }
    CHECK(all);
    CHECK(!mv_desc_unpack(buf, n, {200, 200, 48000, true, false}, back, &present));            /* 360 x 360 no longer fits */
    CHECK(!mv_desc_unpack(buf, n, {360, 360, 48000, false, true}, back, &present));
    CHECK(!mv_desc_unpack(nullptr, 0, kHttp360, back, &present));
    /* the keeper: take_store once per change; a start uses the copy until the bus speaks */
    MvDescKeeper k(kHttp360);
    size_t got = 0;
    CHECK(!k.take_store(buf, sizeof buf, &got));
    CHECK(k.on_bus(feed().c_str()) == MvDescEvent::Changed && k.take_store(buf, sizeof buf, &got) && !k.take_store(buf, sizeof buf, &got));
    MvDescKeeper start(kHttp360);
    CHECK(start.load_stored(buf, got) && start.present() && start.running() && start.generation() == 1 && !start.bus_has_spoken());
    CHECK(start.on_bus(feed("b").c_str()) == MvDescEvent::Changed);
    CHECK(!start.load_stored(buf, got));                                                         /* the bus has spoken */
    MvDescKeeper damaged(kHttp360);
    buf[3] ^= 1;
    CHECK(!damaged.load_stored(buf, got) && !damaged.present());
}

static void test_keeper_threads() {
    g_ops = {lk, ul, nullptr};
    MvDescKeeper k(kHttp360, &g_ops);
    std::vector<std::string> texts;
    for (int i = 0; i < 6; ++i) {
        char tail[32];
        snprintf(tail, sizeof tail, "/f%d.mjpeg", i);
        texts.push_back(feed(i % 2 ? "b" : "a", tail));
    }
    bool torn = false;
    std::thread writer([&] { for (int r = 0; r < 4000; ++r) k.on_bus(texts[r % texts.size()].c_str()); });
    std::thread reader([&] {
        for (int r = 0; r < 4000; ++r) {
            MvDescriptor d;
            uint32_t gen;
            if (k.snapshot(d, gen)) {
                const char* tail = d.url + d.path_off;
                if (strncmp(tail, "/f", 2) != 0 || (d.variant[0] == 'a') != ((tail[2] - '0') % 2 == 0)) torn = true;
            }
        }
    });
    writer.join();
    reader.join();
    CHECK(!torn);
}

/* ---- the buffers and the intake ---- */
/* a JPEG of w x h: SOI, a SOF0 segment, a filler of n bytes (made from `seed`), EOI */
static std::vector<uint8_t> jpeg(int w, int h, size_t n, unsigned seed = 1) {
    std::vector<uint8_t> v = {0xFF, 0xD8, 0xFF, 0xC0, 0x00, 0x0B, 0x08, (uint8_t)(h >> 8), (uint8_t)h, (uint8_t)(w >> 8), (uint8_t)w, 0x01, 0x01, 0x11, 0x00};
    for (size_t i = 0; i < n; ++i) v.push_back((uint8_t)((i * 7 + seed * 31) & 0x7F));
    v.push_back(0xFF);
    v.push_back(0xD9);
    return v;
}

static void test_jpeg_look() {
    int w = 0, h = 0;
    bool prog = true;
    std::vector<uint8_t> j = jpeg(360, 240, 100);
    CHECK(mv_jpeg_size(j.data(), j.size(), &w, &h, &prog) && w == 360 && h == 240 && !prog);
    CHECK(mv_jpeg_check(j.data(), j.size(), 360, 240) && !mv_jpeg_check(j.data(), j.size(), 240, 360));
    CHECK(!mv_jpeg_check(j.data(), j.size() - 1, 360, 240));                       /* cut: no EOI */
    CHECK(!mv_jpeg_check(nullptr, 100, 360, 240) && !mv_jpeg_check(j.data(), 3, 360, 240));
    j[3] = 0xC2;                                                                   /* progressive */
    CHECK(!mv_jpeg_size(j.data(), j.size(), &w, &h, &prog) && prog);
    j[3] = 0xC0;
    j[0] = 0;
    CHECK(!mv_jpeg_size(j.data(), j.size(), &w, &h, &prog));
    j = jpeg(8, 8, 10);
    j[5] = 0x04;                                                                   /* a frame header too short to hold a size */
    CHECK(!mv_jpeg_size(j.data(), j.size(), &w, &h, nullptr));
    /* segments before the frame header are skipped; a scan before one is not a picture we can size */
    std::vector<uint8_t> k = {0xFF, 0xD8, 0xFF, 0xDB, 0x00, 0x04, 0x11, 0x22, 0xFF, 0xC0, 0x00, 0x0B, 0x08, 0x00, 0x30, 0x00, 0x40, 0x01, 0x01, 0x11, 0x00, 0xFF, 0xD9};
    CHECK(mv_jpeg_size(k.data(), k.size(), &w, &h, nullptr) && w == 64 && h == 48 && mv_jpeg_check(k.data(), k.size(), 64, 48));
    std::vector<uint8_t> sos = {0xFF, 0xD8, 0xFF, 0xDA, 0x00, 0x04, 0x01, 0x00, 0xFF, 0xC0, 0x00, 0x0B, 0x08, 0x00, 0x30, 0x00, 0x40, 0x01, 0x01, 0x11, 0x00, 0xFF, 0xD9};
    CHECK(!mv_jpeg_size(sos.data(), sos.size(), &w, &h, nullptr));
    std::vector<uint8_t> trail = {0xFF, 0xD8, 0xFF, 0xDB, 0x00, 0x04, 0x11, 0x22};
    CHECK(!mv_jpeg_size(trail.data(), trail.size(), &w, &h, nullptr));
}

static void test_slots() {
    std::vector<uint8_t> b0(64), b1(64), b2(64);
    MvSlots two(b0.data(), b1.data(), nullptr, 64);
    CHECK(two.count() == 2 && two.capacity() == 64 && !two.ready() && two.current(nullptr) == nullptr);
    uint8_t* w = two.begin_write();
    w[0] = 1;
    two.end_write(10, true);
    CHECK(two.ready() && two.stats().written == 1);
    CHECK(two.adopt() && !two.ready());
    size_t len = 0;
    CHECK(two.current(&len)[0] == 1 && len == 10);
    /* a picture in use is never written: two finished pictures while it is held, newest wins */
    for (uint8_t v = 2; v <= 4; ++v) { uint8_t* x = two.begin_write(); CHECK(x != two.current(nullptr)); x[0] = v; two.end_write(v, true); }
    CHECK(two.stats().replaced == 2 && two.stats().written == 4 && two.current(nullptr)[0] == 1);
    CHECK(two.adopt() && two.current(&len)[0] == 4 && len == 4);
    /* a write that is begun and not finished does not tear the one in use, and the next begin starts over */
    uint8_t* half = two.begin_write();
    half[0] = 9;
    CHECK(two.current(nullptr)[0] == 4 && !two.ready());
    two.end_write(0, false);
    CHECK(two.stats().aborted == 1 && !two.ready() && two.current(nullptr)[0] == 4);
    two.begin_write();
    two.begin_write();                                                             /* begun twice: the first is aborted */
    CHECK(two.stats().aborted == 2);
    two.end_write(1, false);
    /* three buffers: a finished picture waits while the next is written */
    MvSlots three(b0.data(), b1.data(), b2.data(), 64);
    three.begin_write()[0] = 1; three.end_write(1, true);
    three.begin_write()[0] = 2;
    CHECK(three.ready() && three.stats().replaced == 0);                           /* the finished one is kept until the new one is done */
    three.end_write(2, true);
    CHECK(three.stats().replaced == 1 && three.adopt() && three.current(nullptr)[0] == 2);
    /* adopt_checked: a picture that fails is dropped and counted; the one in use stays */
    struct Rule { static bool no(void*, const uint8_t*, size_t) { return false; } static bool yes(void*, const uint8_t*, size_t) { return true; } };
    three.begin_write()[0] = 3; three.end_write(3, true);
    CHECK(!three.adopt_checked(Rule::no, nullptr) && three.stats().rejected == 1 && three.current(nullptr)[0] == 2 && !three.ready());
    three.begin_write()[0] = 4; three.end_write(4, true);
    CHECK(three.adopt_checked(Rule::yes, nullptr) && three.current(nullptr)[0] == 4);
    CHECK(!three.adopt_checked(Rule::yes, nullptr));
    /* drop_current and drop_ready: nothing shown any more, a waiting picture counted as replaced */
    three.begin_write()[0] = 5; three.end_write(5, true);
    three.drop_ready();
    CHECK(!three.ready() && three.stats().replaced == 2);
    three.drop_ready();
    CHECK(three.stats().replaced == 2);
    three.drop_current();
    CHECK(three.current(nullptr) == nullptr);
    MvFrameInfo info;
    CHECK(!three.current_info(&info));
}

static int g_wakes = 0;
static void wake(void*) { ++g_wakes; }

static void test_intake() {
    std::vector<uint8_t> b0(128), b1(128), b2(128);
    MvSlots slots(b0.data(), b1.data(), b2.data(), 128);
    MvIntake in(&slots, wake, nullptr);
    const std::vector<uint8_t> j = jpeg(64, 48, 60);
    MvFrameInfo info;
    info.sequence = 4294967295LL;                                                  /* a 32-bit counter's last value is not "none" */
    info.capture_time = 1798148400.04;
    info.arrived_ms = 777;
    CHECK(in.deliver(j.data(), j.size(), info) && g_wakes == 1 && in.received() == 1 && slots.ready());
    CHECK(in.last_sequence() == 4294967295LL && in.last_sequence() > 0 && in.last_arrival_ms() == 777 && in.last_capture_time() == 1798148400.04);
    CHECK(slots.adopt());
    MvFrameInfo got;
    CHECK(slots.current_info(&got) && got.sequence == 4294967295LL && got.capture_time == 1798148400.04 && got.arrived_ms == 777);
    size_t len = 0;
    CHECK(!memcmp(slots.current(&len), j.data(), j.size()) && len == j.size());
    /* refused: too big for the buffer, not a JPEG, cut */
    CHECK(!in.deliver(jpeg(64, 48, 200).data(), 204 + 15, info));
    std::vector<uint8_t> bad = j;
    bad[0] = 0;
    CHECK(!in.deliver(bad.data(), bad.size(), info));
    CHECK(!in.deliver(j.data(), j.size() - 1, info));
    CHECK(!in.deliver(nullptr, 10, info) && !in.deliver(j.data(), 3, info));
    CHECK(in.refused() == 5 && in.received() == 1);
    /* begin / end: a source that writes into the buffer itself; a broken picture is refused and the old one stays */
    size_t cap = 0;
    uint8_t* b = in.begin(&cap);
    CHECK(cap == 128);
    memcpy(b, j.data(), j.size());
    in.end(info, j.size(), true);
    CHECK(in.received() == 2 && slots.ready());
    in.begin(&cap);
    in.abort();
    CHECK(in.refused() == 5 && slots.stats().aborted == 1);
    in.begin(&cap);
    in.end(info, 0, false);
    CHECK(in.refused() == 6);
}

static void test_slots_threads() {
    g_ops = {lk, ul, nullptr};
    std::vector<uint8_t> b0(256), b1(256), b2(256);
    MvSlots slots(b0.data(), b1.data(), b2.data(), 256, &g_ops);
    bool torn = false;
    std::thread writer([&] {
        for (unsigned r = 1; r <= 3000; ++r) {
            uint8_t* b = slots.begin_write();
            for (size_t i = 0; i < 256; ++i) b[i] = (uint8_t)r;
            slots.end_write(256, true);
        }
    });
    std::thread reader([&] {
        for (int r = 0; r < 3000; ++r) {
            slots.adopt();
            size_t len = 0;
            const uint8_t* c = slots.current(&len);
            if (c) for (size_t i = 1; i < 256; ++i) if (c[i] != c[0]) torn = true;
        }
    });
    writer.join();
    reader.join();
    CHECK(!torn);
    const MvSlotStats s = slots.stats();
    CHECK(s.written == 3000 && s.written == s.adopted + s.replaced + (slots.ready() ? 1u : 0u));
}

int mv_core_corpus_selftest();

int main() {
    test_golden_and_choice();
    test_choice_rules();
    test_addresses_are_dropped_before_the_choice();
    test_gone_and_limits();
    test_schema_first();
    test_strict_description();
    test_keeper();
    test_stored_copy();
    test_keeper_threads();
    test_jpeg_look();
    test_slots();
    test_intake();
    test_slots_threads();
    fails += mv_core_corpus_selftest();
    printf("sizeof(MvDescriptor) = %zu\n", sizeof(MvDescriptor));
    printf(fails ? "mv_core: %d FAILED\n" : "mv_core: all passed\n", fails);
    return fails ? 1 : 0;
}
