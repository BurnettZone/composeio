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
 *
 *   pio run -e native_canvas_state && .pio/build/native_canvas_state/program
 *
 * Colours are read back through the display driver: the test draws a one pixel mark in the colour in force and
 * compares the panel word with the word the same colour gives when drawn directly (so the panel's byte order
 * does not matter here).
 */
#ifdef CANVAS_STATE_TEST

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

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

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
static void render_first_band(TheCanvas& c, void (*fn)(Canvas&, void*), void* ud) { c.render_rows(fn, ud, 0, 1); }   /* rows 0 and 1: the marks and their references */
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

int main() {
    run_depths(THE_NAME);
    run_extra_restores(THE_NAME);
    run_two_scopes(THE_NAME);
    run_new_pass(THE_NAME);
    printf("canvas_state: %d passed, %d failed\n", g_pass, g_fail);
    return g_fail ? 1 : 0;
}

#endif /* CANVAS_STATE_TEST */
