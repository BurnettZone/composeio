/*
 * dradis_icons_host.cpp -- the scope's picture table (env native_dradis_icons, native_dradis_icons_nopsram).
 *
 * The real dradis_contacts.cpp and the real QualiaCanvas (picture decoding) on the host.  Only the network is
 * replaced: http_fetch gives a bitmap of the size the store holds (128x128 for a ship, 192x192 for a body), or fails
 * for a type the test names, and counts its calls.  A canvas wrapper counts each picture decoded and freed, so the
 * pictures held at any moment, and their pixel memory, are known.  The clock is set by hand.
 *
 *   1. The five systems of the game, one after the other, 20 jumps: every star and planet picture is there each time.
 *   2. Ship types over the whole list the game can send: every one is there when listed.
 *   3. (No-PSRAM table) more types on the scope than places: no picture on the scope is dropped for another, the
 *      rest are drawn without a picture, and get theirs as soon as the scope gives a place back; the type off the
 *      scope longest goes first.
 *   4. A failed load is not tried again for 5 s, then later, and once it works the picture is there.
 *   5. Every picture decoded is freed again (evictions and free_icons); pixel memory is counted.
 *
 * usage: native_dradis_icons     Exit 0 = every check passed.
 */
#include "canvas_qualia.h"
#include "config_fetch.h"
#include "widgets/dradis_contacts.h"

/* cJSON: its one source file, from the ESP-IDF package named in platformio.ini, built as part of this file. */
#include <cJSON.c>

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <set>
#include <string>
#include <vector>

int g_host_log_error_count = 0, g_host_log_warn_count = 0;
int64_t g_host_clock_us = 1000000;

static int g_fail = 0, g_checks = 0;
#define CHECK_MSG(c, ...) do { ++g_checks; if (!(c)) { printf("FAIL line %d: ", __LINE__); printf(__VA_ARGS__); \
                               printf("\n"); ++g_fail; } } while (0)

/* ---- the network ---- */
static std::set<std::string> g_failing;              /* "dir/type" that fail to fetch */
static std::map<std::string, int> g_fetches;         /* "dir/type" -> calls */
static std::string g_last_key;                       /* the key of the last fetch, for the decode that follows */

char* http_fetch(const char* uri, size_t* n, size_t) {
    if (n) *n = 0;
    const char* p = strstr(uri, "/icons/");
    if (!p) return nullptr;
    std::string key(p + 7);
    key = key.substr(0, key.size() - 4);                 /* drop ".bmp" */
    g_fetches[key]++;
    g_last_key = key;
    if (g_failing.count(key)) return nullptr;
    const int side = (key.rfind("stellar/", 0) == 0) ? 192 : 128;
    const size_t px = (size_t)side * side * 4, total = 54 + px;
    uint8_t* b = static_cast<uint8_t*>(calloc(total + 1, 1));
    b[0] = 'B'; b[1] = 'M';
    auto le32 = [&](int o, uint32_t v) { for (int i = 0; i < 4; i++) b[o + i] = (uint8_t)(v >> (8 * i)); };
    le32(2, (uint32_t)total); le32(10, 54); le32(14, 40);
    le32(18, (uint32_t)side); le32(22, (uint32_t)side);
    b[26] = 1; b[28] = 32;
    for (size_t i = 54; i < total; i++) b[i] = 0x80;
    if (n) *n = total;
    return reinterpret_cast<char*>(b);
}

/* ---- the canvas: the real decoder, with a count of what is held ---- */
struct CountingCanvas : QualiaCanvas {
    std::map<ImageHandle, std::string> live;         /* handle -> "dir/type" */
    std::map<ImageHandle, size_t> bytes;
    int decoded = 0, freed = 0;
    /* every picture held, the motion arrow (one 128x128 picture, loaded once) included */
    size_t live_bytes() const { size_t s = 0; for (auto& kv : bytes) s += kv.second; return s; }
    ImageHandle decode_image(const uint8_t* d, size_t len) override {
        ImageHandle h = QualiaCanvas::decode_image(d, len);
        if (h) {
            uint32_t w = d[18] | (d[19] << 8), ht = d[22] | (d[23] << 8);
            live[h] = g_last_key; bytes[h] = (size_t)w * ht * 3;   /* RGB565 + alpha: 3 bytes a pixel */
            decoded++;
        }
        return h;
    }
    void free_image(ImageHandle h) override {
        if (live.erase(h)) { bytes.erase(h); freed++; }
        QualiaCanvas::free_image(h);
    }
    bool has(const std::string& key) const { for (auto& kv : live) if (kv.second == key) return true; return false; }
    int count_dir(const char* dir) const {
        int n = 0; std::string d = std::string(dir) + "/";
        for (auto& kv : live) if (kv.second.rfind(d, 0) == 0 && kv.second != "dradis/directional_indicator") n++;
        return n;
    }
};

struct Fixture {
    CountingCanvas canvas;
    DradisContactsWidget w;
    Fixture() : w("scope", &canvas) {}
    void contacts(const std::vector<std::string>& types) {
        std::string j = "[";
        for (size_t i = 0; i < types.size(); i++) {
            char b[200];
            snprintf(b, sizeof b, "%s{\"id\":\"c%zu\",\"type\":\"%s\",\"bearing\":%zu,\"range\":0.5,\"allegiance\":\"neutral\"}",
                     i ? "," : "", i, types[i].c_str(), (i * 20) % 360);
            j += b;
        }
        w.set_source((j + "]").c_str());
    }
    void bodies(const std::vector<std::string>& types) {
        std::string j = "[";
        for (size_t i = 0; i < types.size(); i++) {
            char b[200];
            snprintf(b, sizeof b, "%s{\"type\":\"%s\",\"bearing\":%zu,\"range_ls\":20}", i ? "," : "", types[i].c_str(),
                     (i * 90) % 360);
            j += b;
        }
        w.set_bodies((j + "]").c_str());
    }
    /* The world sends the same frame every second; a burst of new types takes one update per type. */
    void settle_contacts(const std::vector<std::string>& t, int updates = 20) { for (int i = 0; i < updates; i++) contacts(t); }
    void settle_bodies(const std::vector<std::string>& t, int updates = 20) { for (int i = 0; i < updates; i++) bodies(t); }
};

/* The game's first five systems: star and planet type of each (from the world's entity table). */
static const char* kSystems[5][2] = {
    {"star_sun", "planet_blue"}, {"star_bright", "planet_blue2"}, {"star_flares", "planet_dark"},
    {"star_nasa", "planet_blue"}, {"star_sun", "planet_dark"},
};
/* All the ship types the game sends. */
static const char* kShips[13] = {
    "basestar", "resurrection_ship", "raider", "raider_squadron", "heavy_raider", "viper", "viper_squadron",
    "raptor", "civilian1", "civilian2", "civilian3", "large_unknown", "small_unknown",
};

static void test_five_systems() {
    Fixture f;
    for (int jump = 0; jump < 20; jump++) {
        const char* const* s = kSystems[jump % 5];
        f.settle_bodies({s[0], s[1]}, 3);
        CHECK_MSG(f.canvas.has(std::string("stellar/") + s[0]) && f.canvas.has(std::string("stellar/") + s[1]),
                  "jump %d: star %s or planet %s has no picture", jump, s[0], s[1]);
    }
#if defined(CONFIG_SPIRAM)
    CHECK_MSG(f.canvas.count_dir("stellar") == 7, "seven body pictures held after the tour, %d", f.canvas.count_dir("stellar"));
#else
    CHECK_MSG(f.canvas.count_dir("stellar") == 6, "the six places of the small table are full, %d", f.canvas.count_dir("stellar"));
#endif
}

static void test_all_ships() {
    Fixture f;
    /* four ships on the scope per jump, moving along the whole list */
    for (int jump = 0; jump < 13; jump++) {
        std::vector<std::string> t;
        for (int k = 0; k < 4; k++) t.push_back(kShips[(jump + k) % 13]);
        f.settle_contacts(t, 6);
        for (auto& x : t) CHECK_MSG(f.canvas.has("dradis/" + x), "jump %d: ship %s has no picture", jump, x.c_str());
    }
#if defined(CONFIG_SPIRAM)
    CHECK_MSG(f.canvas.count_dir("dradis") == 13, "13 ship pictures held, %d", f.canvas.count_dir("dradis"));
#else
    CHECK_MSG(f.canvas.count_dir("dradis") == 8, "the eight places of the small table are full, %d", f.canvas.count_dir("dradis"));
#endif
}

static void test_more_types_than_places() {
    Fixture f;
    std::vector<std::string> ten;
    for (int i = 0; i < 10; i++) ten.push_back(kShips[i]);
    f.settle_contacts(ten, 30);
    const int held = f.canvas.count_dir("dradis");
    CHECK_MSG(f.canvas.freed == 0, "nothing on the scope was dropped to make room: %d freed", f.canvas.freed);
    const int decoded_before = f.canvas.decoded;
    f.settle_contacts(ten, 10);
    CHECK_MSG(f.canvas.decoded == decoded_before, "no thrashing: %d more loads", f.canvas.decoded - decoded_before);
#if defined(CONFIG_SPIRAM)
    CHECK_MSG(held == 10, "with PSRAM all 10 are held, %d", held);
#else
    CHECK_MSG(held == 8, "no-PSRAM table holds 8 of 10 on the scope, %d", held);
    /* the pictures that were on the scope are all still there: none was dropped for another on the scope */
    int still = 0; for (auto& t : ten) if (f.canvas.has("dradis/" + t)) still++;
    CHECK_MSG(still == 8, "8 of the 10 keep their picture, %d", still);
#endif
    /* the scope shrinks to 3 types: the others get places as they are asked for, and every one of the 10 types
       can be shown (in turn) without a type being left out for good */
    for (int round = 0; round < 10; round++) {
        std::vector<std::string> one = {ten[round]};
        f.settle_contacts(one, 3);
        CHECK_MSG(f.canvas.has("dradis/" + ten[round]), "type %s asked alone has no picture", ten[round].c_str());
    }
}

static void test_oldest_off_scope_goes_first() {
    Fixture f;
    for (int i = 0; i < 13; i++) f.settle_contacts({kShips[i]}, 2);     /* one type per update burst: oldest first */
#if !defined(CONFIG_SPIRAM)
    /* table of 8: the last 8 shown are held, the first 5 were dropped in order */
    for (int i = 0; i < 13; i++)
        CHECK_MSG(f.canvas.has(std::string("dradis/") + kShips[i]) == (i >= 5), "type %s held=%d", kShips[i],
                  (int)f.canvas.has(std::string("dradis/") + kShips[i]));
    /* ask for the oldest held (index 5) again, then add a new one: index 6 is the oldest off the scope now */
    f.settle_contacts({kShips[5]}, 2);
    f.settle_contacts({kShips[0]}, 2);
    CHECK_MSG(f.canvas.has("dradis/basestar"), "basestar came back");
    CHECK_MSG(f.canvas.has(std::string("dradis/") + kShips[5]), "type shown just before is kept");
    CHECK_MSG(!f.canvas.has(std::string("dradis/") + kShips[6]), "oldest off the scope was dropped");
#else
    for (int i = 0; i < 13; i++) CHECK_MSG(f.canvas.has(std::string("dradis/") + kShips[i]), "type %s held", kShips[i]);
#endif
}

static void test_failed_load_tried_again() {
    Fixture f;
    g_fetches.clear();
    g_failing.insert("dradis/viper");
    for (int i = 0; i < 40; i++) f.contacts({"viper"});          /* 40 updates in the same second */
    CHECK_MSG(g_fetches["dradis/viper"] == 1, "one try in the first second, %d", g_fetches["dradis/viper"]);
    CHECK_MSG(!f.canvas.has("dradis/viper"), "no picture yet");
    g_host_clock_us += 4000000;                                  /* 4 s: still too early */
    for (int i = 0; i < 10; i++) f.contacts({"viper"});
    CHECK_MSG(g_fetches["dradis/viper"] == 1, "no try before 5 s, %d", g_fetches["dradis/viper"]);
    g_host_clock_us += 2000000;                                  /* 6 s: second try, fails again */
    for (int i = 0; i < 10; i++) f.contacts({"viper"});
    CHECK_MSG(g_fetches["dradis/viper"] == 2, "second try after 5 s, %d", g_fetches["dradis/viper"]);
    g_host_clock_us += 6000000;                                  /* 6 s later: the wait is now 10 s */
    for (int i = 0; i < 10; i++) f.contacts({"viper"});
    CHECK_MSG(g_fetches["dradis/viper"] == 2, "wait doubled, %d", g_fetches["dradis/viper"]);
    g_failing.clear();                                           /* the store comes back */
    g_host_clock_us += 5000000;
    for (int i = 0; i < 10; i++) f.contacts({"viper"});
    CHECK_MSG(f.canvas.has("dradis/viper"), "picture arrives once the store works");
    CHECK_MSG(g_fetches["dradis/viper"] == 3, "and is fetched once, %d", g_fetches["dradis/viper"]);
    /* a failed body picture the same way */
    g_failing.insert("stellar/star_nasa");
    f.settle_bodies({"star_nasa"}, 3);
    CHECK_MSG(!f.canvas.has("stellar/star_nasa"), "body not loaded while failing");
    g_failing.clear(); g_host_clock_us += 7000000;
    f.settle_bodies({"star_nasa"}, 3);
    CHECK_MSG(f.canvas.has("stellar/star_nasa"), "body picture arrives later");
}

static void test_memory_given_back() {
    Fixture f;
    for (int jump = 0; jump < 20; jump++) {
        const char* const* s = kSystems[jump % 5];
        f.settle_bodies({s[0], s[1]}, 3);
        std::vector<std::string> t;
        for (int k = 0; k < 4; k++) t.push_back(kShips[(jump * 3 + k) % 13]);
        f.settle_contacts(t, 6);
        CHECK_MSG(f.canvas.live.size() == (size_t)(f.canvas.decoded - f.canvas.freed), "live count equals decoded minus freed");
    }
    for (int i = 0; i < 13; i++) f.settle_contacts({kShips[i]}, 2);
    const char* bodies[12] = {"star_sun", "star_flares", "star_bright", "star_nasa", "planet_blue", "planet_blue2",
                              "planet_dark", "celestial_distant", "asteroid_1", "asteroid_2", "asteroid_3_4", "asteroid_5"};
    for (int i = 0; i < 12; i++) f.settle_bodies({bodies[i]}, 2);
    f.contacts({kShips[0], kShips[1], kShips[2], kShips[3], kShips[4], kShips[5], kShips[6], kShips[7], kShips[8],
                kShips[9], kShips[10], kShips[11], kShips[12]});
    const size_t held = f.canvas.live_bytes();
    printf("pixel memory held, every picture the game has shown: %zu bytes (%d ship + %d body pictures + the motion arrow)\n", held,
           f.canvas.count_dir("dradis"), f.canvas.count_dir("stellar"));
#if defined(CONFIG_SPIRAM)
    CHECK_MSG(held <= (size_t)(16 + 1) * 49152 + (size_t)12 * 110592, "within the table's own bound, %zu", held);
#else
    CHECK_MSG(held <= (size_t)(8 + 1) * 49152 + (size_t)6 * 110592, "within the old size, %zu", held);
#endif
    f.w.free_icons(f.canvas);
    CHECK_MSG(f.canvas.live.empty() && f.canvas.live_bytes() == 0, "free_icons gives back all %zu pictures", f.canvas.live.size());
    CHECK_MSG(f.canvas.decoded == f.canvas.freed, "decoded %d freed %d", f.canvas.decoded, f.canvas.freed);
}

static void test_decode_time() {
    Fixture f;
    auto t0 = std::chrono::steady_clock::now();
    f.settle_bodies({"star_sun"}, 1);
    auto t1 = std::chrono::steady_clock::now();
    f.settle_contacts({"viper"}, 1);
    auto t2 = std::chrono::steady_clock::now();
    printf("host time for one load (fake fetch + real decode): body %.2f ms, ship %.2f ms\n",
           std::chrono::duration<double, std::milli>(t1 - t0).count(),
           std::chrono::duration<double, std::milli>(t2 - t1).count());
}

int main() {
    printf("the widget itself (table of %d ship + %d body places): %zu bytes\n", DradisContactsWidget::kMaxIconTypes,
           DradisContactsWidget::kMaxBodyIconTypes, sizeof(DradisContactsWidget));
    test_five_systems();
    test_all_ships();
    test_more_types_than_places();
    test_oldest_off_scope_goes_first();
    test_failed_load_tried_again();
    test_memory_given_back();
    test_decode_time();
    printf("%d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
