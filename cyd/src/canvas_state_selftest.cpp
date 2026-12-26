/*
 * canvas_state_selftest.cpp -- Canvas::save() and restore() on the two embedded canvases, on the host.
 *
 * The band canvas (canvas_esp32.cpp) and the frame buffer canvas (canvas_qualia.cpp) are compiled here unchanged;
 * test/host_stubs stands in for the ESP-IDF headers they use.  Each canvas keeps 8 saved levels.  The checks:
 *   - save and restore always pair, at every depth 0..12: after the restore of save k, the fill colour is the one
 *     the caller had when save k was made if k is within the 8 levels, and is left as the caller changed it
 *     if k is past them (a save past the capacity keeps nothing, and its restore pops nothing);
 *   - the older levels are still the caller's after such a pair (the next restores give back levels 8, 7, ... 1);
 *   - a restore with no save to match does nothing, and the stack still works afterwards;
 *   - a new pass starts with an empty stack: saves left unmatched by one pass do not eat a restore of the next;
 *   - blit_rows leaves the caller's whole state (fill colour, shadow, gradient, opacity, clip, stroke) and both save
 *     counts as they were, at every depth 0..12, and draws the same pixels at every depth; the generic default
 *     called directly does the same while the stack has room (depth 0..7), and past it keeps the counts but cannot
 *     keep the fill colour, which the test records as the stated limit;
 *   - blit_rows with x or y outside -32767..32767 draws nothing and answers false (INT_MIN, INT_MAX and neighbours);
 *
 *   pio run -e native_canvas_state && .pio/build/native_canvas_state/program
 *
 * Colours are read back through the display driver: the test draws a one pixel mark in the colour in force and
 * compares the panel word with the word the same colour gives when drawn directly (so the panel's byte order
 * does not matter here).
 */
#ifdef CANVAS_STATE_TEST

#include <algorithm>
#include <climits>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>
#define private public      /* host test only: read the canvas's own state and counters */
#define protected public
#include "canvas.h"
#ifdef CANVAS_STATE_QUALIA
#include "canvas_qualia.h"          /* the two canvas headers define the same names: one per build */
typedef QualiaCanvas TheCanvas;
#define THE_NAME "qualia"
#else
#include "canvas_esp32.h"
typedef ESP32Canvas TheCanvas;
#define THE_NAME "band"
#endif
#undef private
#undef protected

int g_host_log_error_count = 0;
int g_host_log_warn_count = 0;

static int g_pass = 0, g_fail = 0;
#define CHECK(c, ...) do { if (c) ++g_pass; else { ++g_fail; printf("FAIL %s:%d  ", __FILE__, __LINE__); printf(__VA_ARGS__); printf("\n"); } } while (0)

static const int PW = 40, PH = 32;

class SinkDisplay : public DisplayDriver {
public:
    std::vector<uint16_t> out;                        /* PW*PH panel words; 0xDEAD = never sent */
    SinkDisplay() : out((size_t)PW * PH, 0xDEAD) {}
    void init() override {}
    void set_backlight(uint8_t) override {}
    void transfer_band(const uint16_t* buf, uint16_t y0, uint16_t y1) override {
        memcpy(&out[(size_t)y0 * PW], buf, (size_t)(y1 - y0 + 1) * PW * sizeof(uint16_t));
    }
};

/* 24 colours that survive the 5-6-5 packing exactly and differ from each other */
static const int kColours = 24;
static void colour(int i, uint8_t& r, uint8_t& g, uint8_t& b) {
    r = (uint8_t)(8 * (i % 31 + 1));
    g = (uint8_t)(4 * ((i * 5) % 63 + 1));
    b = (uint8_t)(8 * ((i * 11) % 31 + 1));
}
static void use_colour(Canvas& c, int i) { uint8_t r, g, b; colour(i, r, g, b); c.set_fill_color(r, g, b, 255); }

/* one drawing, run as the pass's draw function: `n` saves each followed by a change of colour, then the restores */
struct Run {
    int saves;                    /* how many save() calls, each followed by a change of colour */
    int extra_restores;           /* restores with nothing left to match, at the end */
};

/* The marks: column i of row 0 is drawn in the colour in force after the i-th restore (column 0: before any save).
 * Row 1 holds the same colours drawn directly, as the reference words. */
static void draw_run(Canvas& c, void* ud) {
    const Run& k = *static_cast<Run*>(ud);
    for (int i = 0; i < kColours; ++i) { use_colour(c, i); c.fill_rect((float)i, 1.0f, 1.0f, 1.0f); }
    use_colour(c, 0);
    c.fill_rect(0.0f, 0.0f, 1.0f, 1.0f);                                /* mark 0: the colour before any save */
    for (int i = 1; i <= k.saves; ++i) { c.save(); use_colour(c, i); }
    for (int i = k.saves; i >= 1; --i) {
        c.restore();
        c.fill_rect((float)(k.saves - i + 1), 0.0f, 1.0f, 1.0f);       /* mark: the colour after restore #(saves-i+1) */
    }
    for (int j = 0; j < k.extra_restores; ++j) {
        c.restore();
        c.fill_rect((float)(k.saves + 1 + j), 0.0f, 1.0f, 1.0f);
    }
}

#ifdef CANVAS_STATE_QUALIA
static void render_first_band(TheCanvas& c, void (*fn)(Canvas&, void*), void* ud) { c.render_bands(fn, ud, 0, 0); }
#else
static void render_first_band(TheCanvas& c, void (*fn)(Canvas&, void*), void* ud) { c.render_rows(fn, ud, 0, 11); }   /* rows 0 to 11 (one band): the marks, their references, the blit */
#endif

template <class C> struct Panel {
    C canvas; SinkDisplay disp;
    Panel() { canvas.set_display(&disp); canvas.create_surface(PW, PH); }
    uint16_t word(int x, int y) const { return disp.out[(size_t)y * PW + x]; }
};

/* the colour the caller has after restore #k of a run of n saves, each followed by a change to the next colour:
 * save k kept colour k-1 (if k is within the capacity), the rest were not kept */
static int expected_colour_after(int n, int restore_no) {
    const int k = n - restore_no + 1;                 /* this restore matches save number k */
    if (k > kMaxStateDepth) return n;                 /* not kept: the colour of the innermost level stays */
    return k - 1;
}

static void run_depths(const char* name) {
    for (int n = 0; n <= 12; ++n) {
        Panel<TheCanvas> p;
        Run run{n, 0};
        render_first_band(p.canvas, draw_run, &run);
        for (int r = 1; r <= n; ++r) {
            const int want = expected_colour_after(n, r);
            CHECK(p.word(r, 0) == p.word(want, 1), "%s: %d saves, restore #%d: colour %d expected", name, n, r, want);
        }
    }
}

static void run_extra_restores(const char* name) {
    for (int n = 0; n <= 10; n += 2) {
        Panel<TheCanvas> p;
        Run run{n, 3};
        render_first_band(p.canvas, draw_run, &run);
        for (int j = 0; j < 3; ++j)               /* nothing left to match: the colour stays the first one */
            CHECK(p.word(n + 1 + j, 0) == p.word(0, 1), "%s: %d saves, extra restore %d: colour 0 expected", name, n, j);
    }
}

/* the colour in force at mark 0 is the first colour; after the full run it is again (marks above). */
static void draw_two_scopes(Canvas& c, void* ud) {
    (void)ud;
    for (int i = 0; i < kColours; ++i) { use_colour(c, i); c.fill_rect((float)i, 1.0f, 1.0f, 1.0f); }
    use_colour(c, 0);
    for (int i = 0; i < 3; ++i) c.restore();                             /* stray restores first: they must leave no debt */
    for (int i = 0; i < 11; ++i) { c.save(); use_colour(c, i + 1); }     /* 11 saves: three of them past the capacity */
    c.restore();                                                         /* matches save 11: not kept, so nothing is undone */
    c.fill_rect(3.0f, 0.0f, 1.0f, 1.0f);                                 /* mark 3: still colour 11 */
    for (int i = 1; i < 11; ++i) c.restore();                            /* all matched */
    c.fill_rect(0.0f, 0.0f, 1.0f, 1.0f);                                 /* mark 0: back to colour 0 */
    c.save(); use_colour(c, 20); c.restore();                            /* the stack works again */
    c.fill_rect(1.0f, 0.0f, 1.0f, 1.0f);                                 /* mark 1: colour 0 */
    for (int i = 0; i < 3; ++i) c.restore();                             /* nothing to match */
    c.save(); use_colour(c, 21); c.restore();
    c.fill_rect(2.0f, 0.0f, 1.0f, 1.0f);                                 /* mark 2: colour 0 */
}

static void draw_leaving_open(Canvas& c, void* ud) {
    (void)ud;
    for (int i = 0; i < 11; ++i) { c.save(); use_colour(c, i + 1); }     /* never restored: the next pass must not see them */
}

static void draw_after_open(Canvas& c, void* ud) {
    (void)ud;
    for (int i = 0; i < kColours; ++i) { use_colour(c, i); c.fill_rect((float)i, 1.0f, 1.0f, 1.0f); }
    c.set_fill_color(0, 0, 0, 255);                                      /* what a new pass starts with */
    c.fill_rect(0.0f, 2.0f, 1.0f, 1.0f);                                 /* reference: the start colour */
    use_colour(c, 5);
    c.save(); use_colour(c, 6); c.restore();                             /* must give back colour 5 */
    c.fill_rect(0.0f, 0.0f, 1.0f, 1.0f);
}

static void run_two_scopes(const char* name) {
    Panel<TheCanvas> p;
    render_first_band(p.canvas, draw_two_scopes, nullptr);
    for (int m = 0; m < 3; ++m)
        CHECK(p.word(m, 0) == p.word(0, 1), "%s: mark %d should be colour 0", name, m);
    CHECK(p.word(3, 0) == p.word(11, 1), "%s: the restore of a save past the capacity undoes nothing (colour 11)", name);
}

static void run_new_pass(const char* name) {
    Panel<TheCanvas> p;
    render_first_band(p.canvas, draw_leaving_open, nullptr);            /* eleven saves left open */
    render_first_band(p.canvas, draw_after_open, nullptr);              /* a new pass: stack empty, so this restore pops */
    CHECK(p.word(0, 0) == p.word(5, 1), "%s: a new pass starts with an empty stack (colour 5 expected)", name);
}


/* ---- blit_rows_default and blit_rows keep the caller's state, at every depth ------------------------------ */

struct Snap {
    uint8_t fr, fg, fb, fa, sr, sg, sb, sa; float sw;
    bool has_clip; float cx, cy, cw, ch;
    bool has_shadow; float shx, shy, shb; uint8_t shr, shg, shb8, sha;
    float opacity, font_size; int grad_type, grad_stops;
    float gx1, gy1, gx2, gy2; uint8_t gs0r, gs0g, gs0b;
    int depth, overflow;
    bool operator==(const Snap& o) const { return memcmp(this, &o, sizeof *this) == 0; }
};
static Snap snap(const TheCanvas& c) {
    Snap k; memset(&k, 0, sizeof k);
    const auto& s = c._state;
    k.fr = s.fill_r; k.fg = s.fill_g; k.fb = s.fill_b; k.fa = s.fill_a;
    k.sr = s.stroke_r; k.sg = s.stroke_g; k.sb = s.stroke_b; k.sa = s.stroke_a; k.sw = s.stroke_width;
    k.has_clip = s.has_clip; k.cx = s.clip_x; k.cy = s.clip_y; k.cw = s.clip_w; k.ch = s.clip_h;
    k.has_shadow = s.has_shadow; k.shx = s.shadow_ox; k.shy = s.shadow_oy; k.shb = s.shadow_blur;
    k.shr = s.shadow_r; k.shg = s.shadow_g; k.shb8 = s.shadow_b; k.sha = s.shadow_a;
    k.opacity = s.opacity; k.font_size = s.font_size; k.grad_type = (int)s.grad_type; k.grad_stops = s.grad_stop_count;
    k.gx1 = s.grad_x1; k.gy1 = s.grad_y1; k.gx2 = s.grad_x2; k.gy2 = s.grad_y2;
    k.gs0r = s.grad_stops[0].r; k.gs0g = s.grad_stops[0].g; k.gs0b = s.grad_stops[0].b;
    k.depth = c._state_depth; k.overflow = c._save_overflow;
    return k;
}

struct BlitRun { int depth; int which; Snap before, after; bool answer; int x, y; };

/* the picture: two pixels, red then blue (rgb565be, high byte first) */
static const uint8_t kRB[4] = {0xF8, 0x00, 0x00, 0x1F};

static void draw_blit(Canvas& c, void* ud) {
    BlitRun& k = *static_cast<BlitRun*>(ud);
    TheCanvas& t = static_cast<TheCanvas&>(c);
    c.set_fill_color(255, 0, 0, 255); c.fill_rect(30.0f, 2.0f, 1.0f, 1.0f);       /* reference: red at (30,2) */
    c.set_fill_color(0, 0, 255, 255); c.fill_rect(31.0f, 2.0f, 1.0f, 1.0f);       /* reference: blue at (31,2) */
    for (int i = 0; i < kColours; ++i) { use_colour(c, i); c.fill_rect((float)i, 1.0f, 1.0f, 1.0f); }
    use_colour(c, 0);
    for (int i = 1; i <= k.depth; ++i) { c.save(); use_colour(c, i); }
    c.set_shadow(2.0f, 3.0f, 4.0f, 9, 8, 7, 200);                                  /* the caller's shadow */
    c.set_stroke_color(1, 2, 3, 255); c.set_stroke_width(2.5f);
    c.set_opacity(0.75f);
    k.before = snap(t);
    const PixelRows two{2, 1, PixelFormat::Rgb565Be, kRB, sizeof kRB};
    if (k.which == 0) k.answer = c.blit_rows_default(k.x, k.y, two);
    else k.answer = c.blit_rows(k.x, k.y, two);
    k.after = snap(t);
    c.set_opacity(1.0f);
    for (int r = 1; r <= k.depth; ++r) { c.restore(); c.fill_rect((float)r, 0.0f, 1.0f, 1.0f); }
    use_colour(c, 0);
}

static void run_blit_keeps(const char* name) {
    for (int depth = 0; depth <= 12; ++depth) for (int which = 0; which < 2; ++which) {
        Panel<TheCanvas> p;
        BlitRun k{depth, which, {}, {}, false, 5, 5};
        render_first_band(p.canvas, draw_blit, &k);
        CHECK(k.answer, "%s: depth %d, call %d: answers true", name, depth, which);
        /* blit_rows keeps all of it at any depth.  The default called directly keeps it while save() has room
         * (depth 0..7); past that it keeps the two counts and cannot keep the fill colour (the stated limit: red
         * here if the default ever learns to keep it, a prompt to change the contract text). */
        const bool room = which == 1 || depth < kMaxStateDepth;
        if (room) {
            CHECK(k.before == k.after, "%s: depth %d, call %d: the caller's state and counts are as they were", name, depth, which);
        } else {
            CHECK(k.before.depth == k.after.depth && k.before.overflow == k.after.overflow, "%s: depth %d, call %d: both counts as they were", name, depth, which);
            CHECK(!(k.before == k.after), "%s: depth %d, call %d: the default called directly cannot keep the state on a full stack", name, depth, which);
        }
        /* the picture is there at 0.75 opacity over background 0: not the pure colours, but not the background either */
        const uint16_t bg = p.word(39, 9);
        CHECK(p.word(5, 5) != bg && p.word(6, 5) != bg && p.word(5, 5) != p.word(6, 5), "%s: depth %d, call %d: both pixels drawn", name, depth, which);
        CHECK(p.word(4, 5) == bg && p.word(7, 5) == bg && p.word(5, 4) == bg && p.word(5, 6) == bg, "%s: depth %d, call %d: nothing around them", name, depth, which);
        for (int r = 1; room && r <= depth; ++r) {
            const int want = expected_colour_after(depth, r);
            CHECK(p.word(r, 0) == p.word(want, 1), "%s: depth %d, call %d: restore #%d after the blit gives colour %d", name, depth, which, r, want);
        }
    }
}

/* blit_rows, by name: after it the caller's fill colour, shadow and gradient are the caller's own, at every depth */
typedef decltype(TheCanvas::_state) StateCopy;
struct NamedRun { int depth; StateCopy before, after; uint8_t fr, fg, fb; };
static void draw_named(Canvas& c, void* ud) {
    NamedRun& k = *static_cast<NamedRun*>(ud);
    TheCanvas& t = static_cast<TheCanvas&>(c);
    use_colour(c, 0);
    for (int i = 1; i <= k.depth; ++i) { c.save(); use_colour(c, i); }
    colour(k.depth, k.fr, k.fg, k.fb);
    const GradientStop stops[2] = {GradientStop(0.0f, 11, 22, 33), GradientStop(1.0f, 44, 55, 66)};
    c.set_linear_gradient(1.0f, 2.0f, 3.0f, 4.0f, stops, 2);
    c.set_shadow(2.0f, 3.0f, 4.0f, 9, 8, 7, 200);
    c.set_opacity(0.75f);                      /* below 1: the band canvas hands over to the default */
    k.before = t._state;
    const uint8_t px[4] = {0xF8, 0x00, 0x00, 0x1F};
    c.blit_rows(5, 5, PixelRows{2, 1, PixelFormat::Rgb565Be, px, sizeof px});
    k.after = t._state;
    for (int r = 1; r <= k.depth; ++r) c.restore();
}
static void run_blit_named(const char* name) {
    for (int depth = 0; depth <= 12; ++depth) {
        Panel<TheCanvas> p;
        NamedRun k{}; k.depth = depth;
        render_first_band(p.canvas, draw_named, &k);
        const auto& a = k.after;
        CHECK(a.fill_r == k.fr && a.fill_g == k.fg && a.fill_b == k.fb && a.fill_a == 255, "%s: depth %d: the caller's fill colour is kept", name, depth);
        CHECK(a.has_shadow && a.shadow_ox == 2.0f && a.shadow_oy == 3.0f && a.shadow_blur == 4.0f &&
              a.shadow_r == 9 && a.shadow_g == 8 && a.shadow_b == 7 && a.shadow_a == 200, "%s: depth %d: the caller's shadow is kept", name, depth);
        CHECK((int)a.grad_type == (int)k.before.grad_type && (int)a.grad_type != 0 && a.grad_stop_count == 2 &&
              a.grad_x1 == 1.0f && a.grad_y1 == 2.0f && a.grad_x2 == 3.0f && a.grad_y2 == 4.0f &&
              a.grad_stops[0].r == 11 && a.grad_stops[1].b == 66, "%s: depth %d: the caller's gradient is kept", name, depth);
        CHECK(memcmp(&k.before, &k.after, sizeof k.before) == 0, "%s: depth %d: the whole state is kept", name, depth);
    }
}

/* the same pixels at every depth: the picture does not depend on how deep the caller is */
static void draw_blit_pixels(Canvas& c, void* ud) {
    const int depth = *static_cast<int*>(ud);
    for (int i = 1; i <= depth; ++i) { c.save(); use_colour(c, i); }
    c.set_shadow(2.0f, 3.0f, 4.0f, 9, 8, 7, 200);
    const PixelRows two{2, 1, PixelFormat::Rgb565Be, kRB, sizeof kRB};
    c.blit_rows_default(5, 5, two);
}
static void run_blit_same_pixels(const char* name) {
    Panel<TheCanvas> p0; int d0 = 0; render_first_band(p0.canvas, draw_blit_pixels, &d0);
    for (int depth = 1; depth <= 12; ++depth) {
        Panel<TheCanvas> p; int d = depth; render_first_band(p.canvas, draw_blit_pixels, &d);
        CHECK(p.disp.out == p0.disp.out, "%s: depth %d draws the same panel as depth 0", name, depth);
    }
}

/* positions outside -32767..32767: false, nothing drawn, the state kept */
static void run_blit_bad_positions(const char* name) {
    const int bad[] = {INT_MIN, INT_MIN + 1, INT_MIN + 48, -32768, 32768, INT_MAX - 48, INT_MAX - 1, INT_MAX};
    for (int which = 0; which < 2; ++which) for (int a : bad) for (int o : {0, 5, a}) for (int swap = 0; swap < 2; ++swap) {
        Panel<TheCanvas> p;
        BlitRun k{3, which, {}, {}, true, swap ? o : a, swap ? a : o};
        render_first_band(p.canvas, draw_blit, &k);
        CHECK(!k.answer, "%s: position %d,%d answers false (call %d)", name, k.x, k.y, which);
        CHECK(k.before == k.after, "%s: position %d,%d: state kept", name, k.x, k.y);
        const uint16_t bg = p.word(39, 9);
        bool clean = true;
        for (int y = 3; y < 12; ++y) for (int x = 0; x < PW; ++x) clean = clean && p.word(x, y) == bg;
        CHECK(clean, "%s: position %d,%d draws nothing (call %d)", name, k.x, k.y, which);
    }
}

int main() {
    run_depths(THE_NAME);
    run_extra_restores(THE_NAME);
    run_two_scopes(THE_NAME);
    run_new_pass(THE_NAME);
    run_blit_keeps(THE_NAME);
    run_blit_named(THE_NAME);
    run_blit_same_pixels(THE_NAME);
    run_blit_bad_positions(THE_NAME);
    printf("canvas_state: %d passed, %d failed\n", g_pass, g_fail);
    return g_fail ? 1 : 0;
}

#endif /* CANVAS_STATE_TEST */
