/*
 * null_unset_host.cpp -- "a bus null reads as an unset name" on the board engine (env native_null_unset).
 *
 * The real scene engine (compose_scene.cpp), the real reactive core and the real band canvas drawing into memory.
 *
 * Part 1: the step file null_unset.golden.txt, which the desktop engine reads too (python/tests/render/
 *   test_bus_null_parity.py): publish a value or a null, then compare what the widgets show.
 * Part 2: every attribute the board lets a name bind, with no declared default (null_rows.compose.yaml): one
 *   name speaks, the picture changes; the name says null, the picture is exactly the one drawn before the name
 *   ever spoke.  This is what keeps the table of built values (reactive_unset_value) honest against the widgets.
 * Part 3: the null as an event: scene_on_bus_value(kSceneKindNull) is a null and never the empty text, and a
 *   null on a name no binding reads changes nothing.
 *
 * usage: native_null_unset CONFIG_DIR     Exit 0 = every check passed.
 */
#include "canvas_esp32.h"
#include "compose_scene.h"
#include "config_fetch.h"
#include "widgets/circle.h"
#include "widgets/gauge.h"
#include "widgets/label.h"
#include "widgets/led.h"
#include "widgets/rectangle.h"

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

int g_host_log_error_count = 0, g_host_log_warn_count = 0;
char* http_fetch(const char*, size_t* n, size_t) { if (n) *n = 0; return nullptr; }

static int g_fail = 0, g_checks = 0;
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)
#define CHECK_MSG(c, ...) do { ++g_checks; if (!(c)) { printf("FAIL line %d: ", __LINE__); printf(__VA_ARGS__); printf("\n"); ++g_fail; } } while (0)

struct MemDisplay : DisplayDriver {
    int w, h;
    std::vector<uint16_t> fb;
    MemDisplay(int w_, int h_) : w(w_), h(h_), fb((size_t)w_ * h_, 0) {}
    void init() override {}
    void transfer_band(const uint16_t* b, uint16_t y0, uint16_t y1) override {
        for (int y = y0; y <= y1; ++y) memcpy(&fb[(size_t)y * w], b + (size_t)(y - y0) * w, w * 2);
    }
    void set_backlight(uint8_t) override {}
    uint64_t hash() const {
        uint64_t h64 = 1469598103934665603ull;
        for (uint16_t p : fb) { h64 ^= p; h64 *= 1099511628211ull; }
        return h64;
    }
};
static void draw_cb(Canvas& c, void* u) { scene_draw(c, static_cast<Scene*>(u)); }

static std::string read_file(const std::string& p) {
    FILE* f = fopen(p.c_str(), "rb");
    if (!f) return "";
    std::string s; char b[4096]; size_t n;
    while ((n = fread(b, 1, sizeof b, f)) > 0) s.append(b, n);
    fclose(f);
    return s;
}

/* One scene on one canvas, with the dirty bands of every arrival drawn as the board does. */
struct Rig {
    MemDisplay disp;
    ESP32Canvas canvas;
    Scene* scene = nullptr;
    double t = 1.0;
    Rig(int w, int h) : disp(w, h) {}
    bool open(const std::string& yaml, int w, int h) {
        canvas.create_surface(w, h);
        canvas.set_display(&disp);
        PanelGeometry geo{w, h, PanelShape::Rect};
        scene = scene_build(yaml.c_str(), yaml.size(), canvas, geo);
        if (!scene) return false;
        scene_set_measure_canvas(scene, &canvas);
        canvas.render_frame(draw_cb, scene);
        return true;
    }
    void close() { if (scene) scene_free(canvas, scene); scene = nullptr; }
    void draw_mask(uint32_t mask) {
        int b = 0;
        while (b < 32) {
            if (!(mask & (1u << b))) { ++b; continue; }
            int b1 = b;
            while (b1 + 1 < 32 && (mask & (1u << (b1 + 1)))) ++b1;
            canvas.render_bands(draw_cb, scene, b, b1);
            b = b1 + 1;
        }
    }
    void value(const char* ns, int kind, double num, bool b, const char* str) {
        scene_clear_dirty_spans(scene);
        draw_mask(scene_on_bus_value(scene, ns, kind, num, b, str, t += 1.0));
    }
    void null(const char* ns) {
        scene_clear_dirty_spans(scene);
        draw_mask(scene_on_bus_null(scene, ns, t += 1.0));
    }
    uint64_t frame() { canvas.render_frame(draw_cb, scene); return disp.hash(); }
};

/* ---------------- part 1: the step file ---------------- */

static std::string fmt_g(double v) { char b[32]; snprintf(b, sizeof b, "%g", v); return b; }

static std::string observe(Scene* s, const std::string& field) {
    bool vis = false;
    auto text = [&](const char* id) {
        Widget* w = scene_find_widget(s, id, nullptr);
        return w ? std::string(static_cast<LabelWidget*>(w)->text()) : std::string("<no widget>");
    };
    if (field == "txt") return text("txt");
    if (field == "plain") return text("plain");
    if (field == "ex") return text("ex");
    if (field == "num" || field == "bare") {
        Widget* w = scene_find_widget(s, field.c_str(), nullptr);
        return w ? fmt_g(static_cast<GaugeWidget*>(w)->value()) : "<no widget>";
    }
    if (field == "col") {
        Widget* w = scene_find_widget(s, "col", nullptr);
        uint8_t c[4] = {0, 0, 0, 0};
        if (w) static_cast<RectangleWidget*>(w)->fill_rgba(c);
        char b[16]; snprintf(b, sizeof b, "#%02X%02X%02X%02X", c[0], c[1], c[2], c[3]);
        return b;
    }
    if (field == "vis") { scene_find_widget(s, "vis", &vis); return vis ? "1" : "0"; }
    if (field == "lamp") {
        Widget* w = scene_find_widget(s, "lamp", nullptr);
        switch (w ? static_cast<LEDWidget*>(w)->state() : LEDState::Off) {
            case LEDState::On:      return "on";
            case LEDState::Off:     return "off";
            case LEDState::Warning: return "warning";
            case LEDState::Danger:  return "danger";
        }
        return "?";
    }
    return "<unknown field " + field + ">";
}

static void publish_line(Rig& rig, const std::string& rest) {
    const size_t sp = rest.find(' ');
    const std::string name = rest.substr(0, sp), val = rest.substr(sp + 1);
    if (val == "null") rig.null(name.c_str());
    else if (val == "true" || val == "false") rig.value(name.c_str(), 1, 0, val == "true", "");
    else if (val[0] == '"') rig.value(name.c_str(), 2, 0, false, val.substr(1, val.size() - 2).c_str());
    else rig.value(name.c_str(), 0, atof(val.c_str()), false, "");
}

static void expect_line(Rig& rig, const std::string& rest, int lineno) {
    size_t pos = 0;
    while (pos < rest.size()) {
        size_t end = rest.find(' ', pos);
        if (end == std::string::npos) end = rest.size();
        const std::string tok = rest.substr(pos, end - pos);
        const size_t eq = tok.find('=');
        const std::string field = tok.substr(0, eq), want = tok.substr(eq + 1);
        const std::string seen = observe(rig.scene, field);
        CHECK_MSG(seen == want, "step file line %d: %s reads '%s', wanted '%s'", lineno, field.c_str(), seen.c_str(), want.c_str());
        pos = end + 1;
    }
    rig.frame();                                       /* and the glass can draw it */
}

static void part1(const std::string& dir) {
    const std::string yaml = read_file(dir + "/null_unset.compose.yaml");
    const std::string steps = read_file(dir + "/null_unset.golden.txt");
    CHECK(!yaml.empty());
    CHECK(!steps.empty());
    Rig rig(320, 240);
    int lineno = 0, expects = 0, nulls = 0, fresh = 0;
    size_t pos = 0;
    while (pos < steps.size()) {
        size_t nl = steps.find('\n', pos);
        if (nl == std::string::npos) nl = steps.size();
        const std::string line = steps.substr(pos, nl - pos);
        pos = nl + 1;
        ++lineno;
        if (line.empty() || line[0] == '#') continue;
        if (line == "@fresh") {
            rig.close();
            CHECK(rig.open(yaml, 320, 240));
            if (!rig.scene) return;
            ++fresh;
        } else if (!line.compare(0, 2, "> ")) {
            if (!rig.scene) { CHECK(false); return; }
            if (line.size() >= 5 && line.compare(line.size() - 5, 5, " null") == 0) ++nulls;
            publish_line(rig, line.substr(2));
        } else if (!line.compare(0, 2, "= ")) {
            ++expects;
            expect_line(rig, line.substr(2), lineno);
        } else {
            CHECK_MSG(false, "step file line %d not understood", lineno);
        }
    }
    rig.close();
    CHECK(fresh == 4);
    CHECK(expects >= 19);
    CHECK(nulls >= 20);
    printf("part 1: step file read: %d fresh scenes, %d expectations, %d nulls\n", fresh, expects, nulls);
}

/* ---------------- part 2: every row, picture before and after ---------------- */

struct Row { const char* id; const char* ns; char kind; double num; bool b; const char* str; };
static const Row kRows[] = {
    {"label_text",    "r/ltext",   'S', 0,  false, "XYZ"},
    {"label_color",   "r/lcol",    'S', 0,  false, "#FF0000"},
    {"gauge_value",   "r/gval",    'N', 80, false, ""},
    {"gauge_label",   "r/glab",    'S', 0,  false, "GL"},
    {"gauge_unit",    "r/gunit",   'S', 0,  false, "kg"},
    {"led_state",     "r/lstate",  'S', 0,  false, "on"},
    {"led_label",     "r/llab",    'S', 0,  false, "lab"},
    {"led_color",     "r/lcolor",  'S', 0,  false, "#00FF00"},
    {"rect_fill",     "r/rfill",   'S', 0,  false, "#FF0000"},
    {"rect_stroke",   "r/rstroke", 'S', 0,  false, "#00FF00"},
    {"rect_x",        "r/rx",      'N', 120, false, ""},
    {"rect_w",        "r/rw",      'N', 12, false, ""},
    {"circle_fill",   "r/cfill",   'S', 0,  false, "#FF0000"},
    {"circle_stroke", "r/cstroke", 'S', 0,  false, "#00FF00"},
    {"checkbox",      "r/chk",     'B', 0,  true,  ""},
    {"monitor",       "r/mon",     'S', 0,  false, "MON"},
    {"callout",       "r/call",    'S', 0,  false, "call"},
    {"relay",         "r/rel",     'S', 0,  false, "on"},
    {"shown",         "r/shown",   'B', 0,  true,  ""},
};

static void speak(Rig& rig, const Row& r) {
    rig.value(r.ns, r.kind == 'N' ? 0 : r.kind == 'B' ? 1 : 2, r.num, r.b, r.str);
}

/* the fill of a rect or circle row, exactly (the glass keeps 5 and 6 bits of it) */
static uint32_t fill_of(Scene* s, const char* id) {
    uint8_t c[4] = {0, 0, 0, 0};
    Widget* w = scene_find_widget(s, id, nullptr);
    if (w && !strcmp(w->widget_type(), "rectangle")) static_cast<RectangleWidget*>(w)->fill_rgba(c);
    else if (w && !strcmp(w->widget_type(), "circle")) static_cast<CircleWidget*>(w)->fill_rgba(c);
    return (uint32_t)c[0] << 24 | (uint32_t)c[1] << 16 | (uint32_t)c[2] << 8 | c[3];
}

static void part2(const std::string& dir) {
    const std::string yaml = read_file(dir + "/null_rows.compose.yaml");
    CHECK(!yaml.empty());
    Rig rig(320, 700);
    if (!rig.open(yaml, 320, 700)) { CHECK(false); return; }
    const uint64_t never = rig.frame();
    const uint32_t rect_fill0 = fill_of(rig.scene, "rect_fill"), circle_fill0 = fill_of(rig.scene, "circle_fill");
    CHECK(scene_binding_count(rig.scene) == (int)(sizeof kRows / sizeof kRows[0]));
    for (const Row& r : kRows) {
        speak(rig, r);
        const uint64_t spoken = rig.frame();
        CHECK_MSG(spoken != never, "row %s: the value changed nothing on the glass (the row proves nothing)", r.id);
        rig.null(r.ns);
        if (!strcmp(r.id, "rect_fill")) CHECK(fill_of(rig.scene, "rect_fill") == rect_fill0);
        if (!strcmp(r.id, "circle_fill")) CHECK(fill_of(rig.scene, "circle_fill") == circle_fill0);
        const uint64_t after = rig.frame();
        CHECK_MSG(after == never, "row %s: after a null the picture is not the one drawn before the name spoke", r.id);
        speak(rig, r);                                 /* the same value again must show again */
        CHECK_MSG(rig.frame() == spoken, "row %s: the same value after a null does not show again", r.id);
        rig.null(r.ns);
        rig.null(r.ns);                                /* a second null in a row changes nothing */
        CHECK_MSG(rig.frame() == never, "row %s: a second null changed the picture", r.id);
    }
    /* all names at once */
    for (const Row& r : kRows) speak(rig, r);
    CHECK(rig.frame() != never);
    for (const Row& r : kRows) rig.null(r.ns);
    CHECK(rig.frame() == never);
    rig.close();
    printf("part 2: %d rows drawn before and after a null\n", (int)(sizeof kRows / sizeof kRows[0]));
}

/* ---------------- part 3: the null as an event ---------------- */

static void part3(const std::string& dir) {
    const std::string yaml = read_file(dir + "/null_unset.compose.yaml");
    Rig rig(320, 240);
    if (!rig.open(yaml, 320, 240)) { CHECK(false); return; }
    rig.value("a/text", 2, 0, false, "hello");
    CHECK(observe(rig.scene, "txt") == "hello");
    /* the event's kind, handed on as an int: a null, never the empty text */
    const uint32_t m = scene_on_bus_value(rig.scene, "a/text", kSceneKindNull, 0, false, "", 9.0);
    CHECK(m != 0);
    CHECK(observe(rig.scene, "txt") == "idle");
    /* the empty text is a value and stays one */
    rig.value("a/text", 2, 0, false, "");
    CHECK(observe(rig.scene, "txt").empty());
    /* a null on a name no binding reads, and on a name with a control-plane look: nothing moves, nothing is asked */
    CHECK(scene_on_bus_null(rig.scene, "no/such/name", 10.0) == 0);
    CHECK(scene_on_bus_null(rig.scene, "_device/x/restart", 11.0) == 0);
    CHECK(scene_on_bus_null(rig.scene, "", 12.0) == 0);
    CHECK(scene_on_bus_null(nullptr, "a/text", 12.0) == 0);
    /* the first word may be a null: the defaults stay */
    rig.close();
    CHECK(rig.open(yaml, 320, 240));
    CHECK(scene_on_bus_null(rig.scene, "a/text", 1.0) == 0 || observe(rig.scene, "txt") == "idle");
    CHECK(observe(rig.scene, "txt") == "idle");
    CHECK(observe(rig.scene, "num") == "25");
    rig.close();
    printf("part 3: the null as an event\n");
}

int main(int argc, char** argv) {
    if (argc < 2) { printf("usage: %s CONFIG_DIR\n", argv[0]); return 2; }
    part1(argv[1]);
    part2(argv[1]);
    part3(argv[1]);
    printf("%d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
