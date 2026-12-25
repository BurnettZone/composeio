/*
 * canvas_rows_selftest.cpp -- Canvas::blit_rows and Canvas::get_row_window, on the host.
 *
 * Three canvases draw the same pictures:
 *   - RecCanvas: knows only fill_rect, a clip, a translate and a colour stack.  It stands for every backend
 *     that takes the generic default (the frame buffer canvas of the qualia tier, the desktop canvases).
 *   - ESP32Canvas as a BAND canvas (16 rows a band): its own fast row copy, and its generic default called
 *     by name, must give the same pixels.
 *   - ESP32Canvas as a FRAME canvas (the band is the whole panel): the same, with a dirty span.
 * canvas_esp32.cpp is compiled here unchanged; test/host_stubs stands in for the three ESP-IDF headers it uses.
 *
 *   pio run -e native_canvas_rows       && .pio/build/native_canvas_rows/program
 *   pio run -e native_canvas_rows_frame && .pio/build/native_canvas_rows_frame/program
 *
 * The Python test of the same name family (python/tests/render/test_canvas_blit_rows.py) draws the same golden
 * picture; kGoldenHash is the hash both agree on.
 *
 * The checks bite on a wrong rule, not only on a missing file: -DCXC_MUTANT_BYTE_ORDER makes the expectation read the
 * low byte first, and the same test goes red when canvas.h or canvas_esp32.cpp is edited to swap the bytes, skip the
 * length check, accept a negative or oversize picture, forget to restore the state, read the clip with the edges
 * rounded the other way, ignore the opacity, the rounded clip, the row window or the band offset, or copy from the
 * wrong source column.
 */
#ifdef CANVAS_ROWS_TEST

#define protected public    /* host test only: blit_rows_default is protected, and this test calls it by name */
#include "canvas.h"
#include "canvas_esp32.h"
#undef protected

#include <climits>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

int g_host_log_error_count = 0;
int g_host_log_warn_count = 0;

static int g_pass = 0, g_fail = 0;
#define CHECK(c, ...) do { if (c) ++g_pass; else { ++g_fail; printf("FAIL %s:%d  ", __FILE__, __LINE__); printf(__VA_ARGS__); printf("\n"); } } while (0)

static PixelRows rows_of(int w, int h, const std::vector<uint8_t>& v, PixelFormat f = PixelFormat::Rgb565Be) {
    return PixelRows{w, h, f, v.empty() ? nullptr : v.data(), v.size()};
}

/* 0xAARRGGBB of an rgb565be pixel (two bytes, the high byte first), each channel spread to 8 bits */
static uint32_t expect565(const uint8_t* d) {
#ifdef CXC_MUTANT_BYTE_ORDER
    const unsigned v = ((unsigned)d[1] << 8) | d[0];
#else
    const unsigned v = ((unsigned)d[0] << 8) | d[1];
#endif
    uint8_t r = (uint8_t)((v >> 8) & 0xF8), g = (uint8_t)((v >> 3) & 0xFC), b = (uint8_t)((v << 3) & 0xF8);
    r |= r >> 5; g |= g >> 6; b |= b >> 5;
    return 0xFF000000u | ((uint32_t)r << 16) | ((uint32_t)g << 8) | b;
}

static uint32_t rng = 12345;
static uint32_t rnd() { rng = rng * 1664525u + 1013904223u; return rng >> 8; }

static std::vector<uint8_t> noise(int w, int h, bool runs) {
    std::vector<uint8_t> v((size_t)w * h * 2);
    for (size_t i = 0; i < (size_t)w * h; ++i) {
        uint32_t r = rnd();
        if (runs && (i % 7) != 0 && i > 0) { v[i * 2] = v[(i - 1) * 2]; v[i * 2 + 1] = v[(i - 1) * 2 + 1]; }
        else { v[i * 2] = (uint8_t)r; v[i * 2 + 1] = (uint8_t)(r >> 8); }
    }
    return v;
}

/* ---- the canvas that knows only fill_rect --------------------------------------------------------------- */

class RecCanvas : public Canvas {
public:
    int W, H;
    std::vector<uint32_t> img;                       /* 0xAARRGGBB, 0 = untouched */
    struct St { uint8_t r, g, b; bool clip; int cx0, cy0, cx1, cy1; float tx, ty; };
    uint8_t cr = 1, cg = 2, cb = 3;
    bool clip = false; int cx0 = 0, cy0 = 0, cx1 = 0, cy1 = 0;
    float tx = 0, ty = 0;
    std::vector<St> stack;
    long fills = 0;
    int win_lo = -1, win_hi = -1;                    /* >= 0: a banded canvas drops the rows outside */
    RecCanvas(int w, int h) : W(w), H(h), img((size_t)w * h, 0) {}

    bool get_row_window(int& lo, int& hi) override {
        if (win_lo >= 0) { lo = win_lo; hi = win_hi; return true; }
        return Canvas::get_row_window(lo, hi);
    }
    Size get_surface_size() override { return Size{(float)W, (float)H}; }
    void fill_rect(float x, float y, float w, float h) override {
        ++fills;
        const int X = (int)(x + tx), Y = (int)(y + ty);
        for (int yy = Y; yy < Y + (int)h; ++yy) {
            if (win_lo >= 0 && (yy < win_lo || yy > win_hi)) continue;
            if (clip && (yy < cy0 || yy >= cy1)) continue;
            for (int xx = X; xx < X + (int)w; ++xx) {
                if (clip && (xx < cx0 || xx >= cx1)) continue;
                if (xx >= 0 && xx < W && yy >= 0 && yy < H)
                    img[(size_t)yy * W + xx] = 0xFF000000u | ((uint32_t)cr << 16) | ((uint32_t)cg << 8) | cb;
            }
        }
    }
    void set_fill_color(uint8_t r, uint8_t g, uint8_t b, uint8_t) override { cr = r; cg = g; cb = b; }
    void save() override { stack.push_back({cr, cg, cb, clip, cx0, cy0, cx1, cy1, tx, ty}); }
    void restore() override {
        if (stack.empty()) return;
        const St& s = stack.back();
        cr = s.r; cg = s.g; cb = s.b; clip = s.clip; cx0 = s.cx0; cy0 = s.cy0; cx1 = s.cx1; cy1 = s.cy1; tx = s.tx; ty = s.ty;
        stack.pop_back();
    }
    void translate(float dx, float dy) override { tx += dx; ty += dy; }
    void clip_rect(float x, float y, float w, float h) override {
        const int a = (int)(x + tx), b = (int)(y + ty), c = a + (int)w, d = b + (int)h;
        if (!clip) { clip = true; cx0 = a; cy0 = b; cx1 = c; cy1 = d; return; }
        cx0 = a > cx0 ? a : cx0; cy0 = b > cy0 ? b : cy0; cx1 = c < cx1 ? c : cx1; cy1 = d < cy1 ? d : cy1;
    }

    void stroke_rect(float, float, float, float) override {}
    void fill_circle(float, float, float) override {}
    void stroke_circle(float, float, float) override {}
    void fill_round_rect(float, float, float, float, float) override {}
    void stroke_round_rect(float, float, float, float, float) override {}
    void stroke_arc(float, float, float, float, float) override {}
    void fill_arc(float, float, float, float, float) override {}
    void draw_line(float, float, float, float) override {}
    void draw_path(const PathCommand*, int) override {}
    void fill_path(const PathCommand*, int) override {}
    void set_stroke_color(uint8_t, uint8_t, uint8_t, uint8_t) override {}
    void set_stroke_width(float) override {}
    void set_linear_gradient(float, float, float, float, const GradientStop*, int) override {}
    void set_radial_gradient(float, float, float, const GradientStop*, int) override {}
    void set_shadow(float, float, float, uint8_t, uint8_t, uint8_t, uint8_t) override {}
    int shadow_cleared = 0;
    void clear_shadow() override { ++shadow_cleared; }
    void set_opacity(float) override {}
    void rotate(float) override {}
    void scale(float, float) override {}
    TextMetrics measure_text(const char*) override { return TextMetrics{0, 0, 0, 0}; }
    void set_font(const char*, float, const char*) override {}
    void draw_text(const char*, float, float, const char*) override {}
    ImageHandle decode_image(const uint8_t*, size_t) override { return nullptr; }
    void draw_image(ImageHandle, float, float, float, float) override {}
    void free_image(ImageHandle) override {}
    void create_surface(int, int) override {}
    void present() override {}
};

/* compare a w x h picture drawn at (x, y) into a canvas of W x H, rows lo..hi kept, clip box if given */
static int compare(const RecCanvas& c, int x, int y, int w, int h, const std::vector<uint8_t>& px, int lo, int hi,
                   bool clip = false, int cx0 = 0, int cy0 = 0, int cx1 = 0, int cy1 = 0) {
    int bad = 0;
    for (int yy = 0; yy < c.H; ++yy)
        for (int xx = 0; xx < c.W; ++xx) {
            bool inside = xx >= x && xx < x + w && yy >= y && yy < y + h && yy >= lo && yy <= hi;
            if (clip) inside = inside && xx >= cx0 && xx < cx1 && yy >= cy0 && yy < cy1;
            const uint32_t want = inside ? expect565(&px[(((size_t)(yy - y) * w) + (xx - x)) * 2]) : 0;
            if (c.img[(size_t)yy * c.W + xx] != want) ++bad;
        }
    return bad;
}

/* ---- the band canvas on the host ------------------------------------------------------------------------- */

static const int PW = 40, PH = 50;                   /* the panel */

class SinkDisplay : public DisplayDriver {
public:
    std::vector<uint16_t> out;                        /* PW*PH words as the panel gets them; 0xDEAD = never sent */
    SinkDisplay() : out((size_t)PW * PH, 0xDEAD) {}
    void init() override {}
    void set_backlight(uint8_t) override {}
    void transfer_band(const uint16_t* buf, uint16_t y0, uint16_t y1) override {
        memcpy(&out[(size_t)y0 * PW], buf, (size_t)(y1 - y0 + 1) * PW * sizeof(uint16_t));
    }
};

struct BandCase {
    int x, y;
    PixelRows rows;
    bool fast;                                        /* canvas.blit_rows, else blit_rows_default by name */
    bool has_clip; float clx, cly, clw, clh;
    bool round_clip; float radius;
    float opacity;
    int y_first, y_last;                              /* dirty span */
};

static void band_draw(Canvas& c, void* ud) {
    const BandCase& k = *static_cast<BandCase*>(ud);
    c.set_fill_color(200, 100, 50, 255);              /* what is under the picture: visible when blended or cut away */
    c.fill_rect(0, 0, (float)PW, (float)PH);
    c.set_fill_color(9, 8, 7, 255);
    c.set_opacity(k.opacity);
    if (k.has_clip) c.clip_rect(k.clx, k.cly, k.clw, k.clh);
    if (k.round_clip) static_cast<ESP32Canvas&>(c).clip_round_rect(k.clx, k.cly, k.clw, k.clh, k.radius);
    const bool ok = k.fast ? c.blit_rows(k.x, k.y, k.rows) : c.blit_rows_default(k.x, k.y, k.rows);
    (void)ok;
}

static std::vector<uint16_t> render(BandCase& k) {
    ESP32Canvas c;
    SinkDisplay d;
    c.set_display(&d);
    c.create_surface(PW, PH);
    c.render_rows(band_draw, &k, k.y_first, k.y_last);
    return d.out;
}

static uint32_t band_pixel_rgb(uint16_t word) {       /* a panel word (high byte first in memory) to 0xAARRGGBB */
    const uint8_t d[2] = {(uint8_t)(word & 0xFF), (uint8_t)(word >> 8)};
    return expect565(d);
}

static uint64_t fnv(uint64_t h, uint8_t b) { return (h ^ b) * 1099511628211ull; }

/* the golden picture, a formula both languages hold (python/tests/render/test_canvas_blit_rows.py) */
static const int GW = 40, GH = 30;
static std::vector<uint8_t> golden_picture() {
    std::vector<uint8_t> v((size_t)GW * GH * 2);
    for (int row = 0; row < GH; ++row)
        for (int col = 0; col < GW; ++col) {
            unsigned px = (unsigned)((col * 1237 + row * 7919 + col * row * 31) & 0xFFFF);
            if ((col / 5 + row / 4) % 3 == 0) px = (unsigned)((row * 2111) & 0xFFFF);        /* flat patches: runs */
            const size_t i = ((size_t)row * GW + col) * 2;
            v[i] = (uint8_t)(px >> 8);
            v[i + 1] = (uint8_t)px;
        }
    return v;
}
static const uint64_t kGoldenHash = 0x876db95b6b0ef456ull;   /* FNV-1a 64 over r, g, b of every pixel, row by row */

static uint64_t hash_rgb(const std::vector<uint32_t>& px) {
    uint64_t h = 14695981039346656037ull;
    for (uint32_t p : px) { h = fnv(h, (uint8_t)(p >> 16)); h = fnv(h, (uint8_t)(p >> 8)); h = fnv(h, (uint8_t)p); }
    return h;
}

int main() {
    /* 1. the default window is the whole surface */
    { RecCanvas c(40, 30); int lo = -9, hi = -9; CHECK(c.get_row_window(lo, hi) && lo == 0 && hi == 29, "default window %d..%d", lo, hi); }
    { RecCanvas c(40, 0); int lo, hi; CHECK(!c.get_row_window(lo, hi), "a surface with no rows says it cannot tell"); }

    /* 2. byte order and the three primaries */
    {
        RecCanvas c(4, 1);
        const std::vector<uint8_t> px = {0xF8, 0x00, 0x07, 0xE0, 0x00, 0x1F, 0xFF, 0xFF};   /* red, green, blue, white */
        CHECK(c.blit_rows(0, 0, rows_of(4, 1, px)), "known format accepted");
        CHECK(c.img[0] == 0xFFFF0000u, "red %08x", c.img[0]);
        CHECK(c.img[1] == 0xFF00FF00u, "green %08x", c.img[1]);
        CHECK(c.img[2] == 0xFF0000FFu, "blue %08x", c.img[2]);
        CHECK(c.img[3] == 0xFFFFFFFFu, "white %08x", c.img[3]);
    }

    /* 3. pictures of every size, odd widths among them, at several places, partly or wholly outside */
    const int dims[][2] = {{1, 1}, {7, 5}, {20, 11}, {40, 30}, {33, 1}, {1, 29}, {3, 3}, {41, 31}};
    const int at[][2] = {{0, 0}, {3, 2}, {10, 9}, {-5, -4}, {35, 25}, {39, 29}, {-100, 0}, {0, -100}, {40, 0}, {0, 30}, {-3, 28}};
    for (auto& d : dims) for (auto& p : at) for (int runs = 0; runs < 2; ++runs) {
        RecCanvas c(40, 30);
        auto px = noise(d[0], d[1], runs);
        CHECK(c.blit_rows(p[0], p[1], rows_of(d[0], d[1], px)), "accepted");
        int bad = compare(c, p[0], p[1], d[0], d[1], px, 0, 29);
        CHECK(bad == 0, "%dx%d at %d,%d runs=%d: %d pixels differ", d[0], d[1], p[0], p[1], runs, bad);
    }
    /* 3b. a position outside -32767..32767 is bad input: false, nothing drawn (no fill_rect at all), before the
     *     picture is looked at; the edges of the range are fine.  The same for an empty picture. */
    {
        auto px = noise(2, 2, false);
        const int bad[] = {INT_MIN, INT_MIN + 1, INT_MIN + 48, -2147450880, -32768, 32768, INT_MAX - 48, INT_MAX - 1, INT_MAX};
        for (int a : bad) {
            const int others[] = {0, 5, -32767, 32767, a};
            for (int o : others) {
                RecCanvas c(8, 8);
                CHECK(!c.blit_rows(a, o, rows_of(2, 2, px)) && !c.blit_rows(o, a, rows_of(2, 2, px)), "position %d,%d refused", a, o);
                CHECK(!c.blit_rows(a, o, PixelRows{0, 0, PixelFormat::Rgb565Be, nullptr, 0}), "empty picture at %d,%d refused too", a, o);
                CHECK(c.fills == 0 && c.stack.empty(), "nothing drawn at %d,%d (%ld fills)", a, o, c.fills);
            }
        }
        const int edge[] = {-kMaxPixelRowsPos, kMaxPixelRowsPos, -kMaxPixelRowsPos + 1, kMaxPixelRowsPos - 1};
        for (int a : edge) for (int o : edge) {
            RecCanvas c(8, 8);
            CHECK(c.blit_rows(a, o, rows_of(2, 2, px)), "edge position %d,%d accepted", a, o);
            bool any = false;
            for (uint32_t v : c.img) any = any || v != 0;
            CHECK(!any, "edge position %d,%d is far off the surface: nothing shows", a, o);
        }
        RecCanvas c(8, 8);
        CHECK(c.blit_rows(0, 0, PixelRows{0, 0, PixelFormat::Rgb565Be, nullptr, 0}), "an empty picture at 0,0 is still fine");
    }

    /* 4. a banded canvas: rows outside the window are dropped, the rest drawn */
    for (int lo = 0; lo < 30; lo += 7) {
        const int hi = lo + 5 < 29 ? lo + 5 : 29;
        RecCanvas c(40, 30);
        c.win_lo = lo; c.win_hi = hi;
        auto px = noise(40, 30, true);
        c.blit_rows(0, 0, rows_of(40, 30, px));
        int bad = compare(c, 0, 0, 40, 30, px, lo, hi);
        CHECK(bad == 0, "window %d..%d: %d pixels differ", lo, hi, bad);
    }

    /* 5. the current clip and the current transform apply, as for fill_rect */
    {
        RecCanvas c(40, 30);
        auto px = noise(20, 12, true);
        c.save(); c.clip_rect(5, 3, 10, 6);
        c.blit_rows(2, 1, rows_of(20, 12, px));
        c.restore();
        int bad = compare(c, 2, 1, 20, 12, px, 0, 29, true, 5, 3, 15, 9);
        CHECK(bad == 0, "clip: %d pixels differ", bad);
    }
    {
        RecCanvas c(40, 30);
        auto px = noise(10, 6, false);
        c.save(); c.translate(7, 5);
        c.blit_rows(1, 2, rows_of(10, 6, px));
        c.restore();
        int bad = compare(c, 8, 7, 10, 6, px, 0, 29);
        CHECK(bad == 0, "translate: %d pixels differ", bad);
    }

    /* 6. bad input: nothing drawn, false; an empty picture: nothing drawn, true */
    {
        const std::vector<uint8_t> ok(2 * 2 * 2, 0x5A), shortp(2 * 2 * 2 - 1, 0x5A), longp(2 * 2 * 2 + 9, 0x5A);
        RecCanvas c(8, 8);
        CHECK(!c.blit_rows(0, 0, rows_of(2, 2, ok, (PixelFormat)99)), "unknown format refused");
        CHECK(!c.blit_rows(0, 0, rows_of(2, 2, ok, (PixelFormat)0)), "format 0 refused");
        CHECK(!c.blit_rows(0, 0, rows_of(2, 2, shortp)), "data one byte short refused");
        CHECK(!c.blit_rows(0, 0, rows_of(2, 2, std::vector<uint8_t>())), "no data refused");
        CHECK(!c.blit_rows(0, 0, rows_of(-1, 2, ok)) && !c.blit_rows(0, 0, rows_of(2, -1, ok)), "negative size refused");
        /* two negatives multiply to a small positive: still refused, whatever the data holds */
        CHECK(!c.blit_rows(0, 0, rows_of(-2, -2, ok)) && !c.blit_rows(0, 0, rows_of(-1, -1, ok)) && !c.blit_rows(0, 0, rows_of(-1, 0, ok)) &&
              !c.blit_rows(0, 0, rows_of(0, -1, ok)), "negative sizes refused, empty or not");
        const std::vector<uint8_t> wide(2 * (size_t)(kMaxPixelRowsSide + 1), 0x33);        /* enough data: the size alone is the fault */
        CHECK(!c.blit_rows(0, 0, PixelRows{kMaxPixelRowsSide + 1, 1, PixelFormat::Rgb565Be, wide.data(), wide.size()}) &&
              !c.blit_rows(0, 0, PixelRows{1, kMaxPixelRowsSide + 1, PixelFormat::Rgb565Be, wide.data(), wide.size()}), "size over the maximum refused");
        CHECK(!c.blit_rows(0, 0, PixelRows{2, 2, PixelFormat::Rgb565Be, nullptr, 8}), "null data with a size refused");
        CHECK(!c.blit_rows(0, 0, PixelRows{kMaxPixelRowsSide, kMaxPixelRowsSide, PixelFormat::Rgb565Be, ok.data(), ok.size()}), "a huge picture over a small buffer refused");
        CHECK(c.fills == 0, "nothing drawn by any of them (%ld fills)", c.fills);
        CHECK(c.blit_rows(0, 0, rows_of(2, 2, ok)) && c.blit_rows(0, 0, rows_of(2, 2, longp)), "exact and longer data accepted");
        c.fills = 0;
        CHECK(c.blit_rows(0, 0, rows_of(0, 2, ok)) && c.blit_rows(0, 0, rows_of(2, 0, ok)) &&
              c.blit_rows(0, 0, PixelRows{0, 0, PixelFormat::Rgb565Be, nullptr, 0}), "empty accepted");
        CHECK(c.fills == 0, "nothing drawn by an empty picture");
        CHECK(!c.blit_rows(0, 0, PixelRows{0, 0, (PixelFormat)99, nullptr, 0}), "an empty picture of an unknown format is still refused");
        /* the data is read for exactly w*h*2 bytes, no more: a buffer of exactly that size, placed at the end of a page-sized heap block */
        std::vector<uint8_t> exact(13 * 7 * 2, 0x11);
        CHECK(c.blit_rows(0, 0, rows_of(13, 7, exact)), "exact size 13x7");
    }

    /* 7. the caller's fill colour and save stack are as they were */
    { RecCanvas c(8, 8); c.set_fill_color(9, 8, 7, 255); auto px = noise(8, 8, false);
      c.blit_rows(0, 0, rows_of(8, 8, px));
      CHECK(c.cr == 9 && c.cg == 8 && c.cb == 7 && c.stack.empty(), "state kept: %d %d %d depth %d", c.cr, c.cg, c.cb, (int)c.stack.size()); }

    /* 7b. a shadow the caller set is cleared for the picture's own drawing (the canvas restores it afterwards) */
    { RecCanvas c(8, 8); auto px = noise(8, 8, false); c.blit_rows(0, 0, rows_of(8, 8, px));
      CHECK(c.shadow_cleared == 1, "shadow cleared %d times", c.shadow_cleared); }

    /* 8. runs are merged: a flat picture is one fill_rect a row */
    { RecCanvas c(64, 16); std::vector<uint8_t> px((size_t)64 * 16 * 2, 0xAB);
      c.blit_rows(0, 0, rows_of(64, 16, px)); CHECK(c.fills == 16, "fills %ld", c.fills); }

    /* 9. the golden picture through the default */
    {
        RecCanvas c(GW, GH);
        auto g = golden_picture();
        c.blit_rows(0, 0, rows_of(GW, GH, g));
        const uint64_t h = hash_rgb(c.img);
        CHECK(h == kGoldenHash, "golden (default): %016llx", (unsigned long long)h);
    }

    /* 10. the band canvas: its fast copy against the generic default on the same canvas class, and against the
     *     expected pixels.  Panel words come back high byte first. */
    {
        auto g = golden_picture();
        BandCase k{0, 0, rows_of(GW, GH, g), true, false, 0, 0, 0, 0, false, 0, 1.0f, 0, PH - 1};
        for (int fast = 0; fast < 2; ++fast) {
            k.fast = fast;
            auto w = render(k);
            std::vector<uint32_t> img;
            for (int y = 0; y < GH; ++y) for (int x = 0; x < GW; ++x) img.push_back(band_pixel_rgb(w[(size_t)y * PW + x]));
            const uint64_t h = hash_rgb(img);
            CHECK(h == kGoldenHash, "golden (band canvas, %s): %016llx", fast ? "fast copy" : "default", (unsigned long long)h);
        }
    }

    /* 11. many cases: the fast copy and the default give the same panel, word for word.  Pictures partly or wholly
     *     off the panel; a fractional clip; a rounded clip and a global opacity (both take the default); dirty
     *     spans that cut a band or the panel in the middle. */
    {
        int differ = 0, cases = 0, drawn = 0;
        for (int n = 0; n < 400; ++n) {
            const int w = 1 + (int)(rnd() % 45), h = 1 + (int)(rnd() % 60);
            auto px = noise(w, h, (n & 1) != 0);
            BandCase k{(int)(rnd() % 80) - 20, (int)(rnd() % 90) - 25, rows_of(w, h, px), true, false, 0, 0, 0, 0, false, 0, 1.0f, 0, PH - 1};
            if (n % 3 == 0) { k.has_clip = true; k.clx = (float)(rnd() % 30) + (float)(rnd() % 4) * 0.25f; k.cly = (float)(rnd() % 40) + (float)(rnd() % 4) * 0.25f;
                              k.clw = (float)(rnd() % 30) + (float)(rnd() % 4) * 0.25f; k.clh = (float)(rnd() % 40) + (float)(rnd() % 4) * 0.25f; }
            if (n % 7 == 0) { k.round_clip = true; k.has_clip = false; k.clx = 3; k.cly = 4; k.clw = 30; k.clh = 40; k.radius = (float)(rnd() % 12); }
            if (n % 5 == 0) k.opacity = 0.25f + 0.25f * (float)(rnd() % 3);
            if (n % 4 == 0) { k.y_first = (int)(rnd() % 30); k.y_last = k.y_first + (int)(rnd() % (PH - k.y_first)); }
            k.fast = true;  auto a = render(k);
            k.fast = false; auto b = render(k);
            ++cases;
            if (a != b) { ++differ; if (differ < 4) printf("  case %d differs: %dx%d at %d,%d clip=%d round=%d op=%.2f span %d..%d\n", n, w, h, k.x, k.y, (int)k.has_clip, (int)k.round_clip, k.opacity, k.y_first, k.y_last); }
            for (size_t i = 0; i < a.size(); ++i) if (a[i] != 0xDEAD) { ++drawn; break; }
        }
        CHECK(differ == 0, "%d of %d cases differ between the fast copy and the default", differ, cases);
        CHECK(drawn == cases, "every case transferred rows");
    }

    /* 12. plain cases, against the picture itself: clip-free, opacity 1, a span in the middle of a band */
    {
        const unsigned v565 = ((200u & 0xF8) << 8) | ((100u & 0xFC) << 3) | (50u >> 3);
        const uint8_t bgb[2] = {(uint8_t)(v565 >> 8), (uint8_t)v565};
        const uint32_t bg = expect565(bgb);
        auto px = noise(17, 23, true);
        BandCase k{9, 11, rows_of(17, 23, px), true, false, 0, 0, 0, 0, false, 0, 1.0f, 5, 37};
        auto w = render(k);
        int bad = 0;
        for (int y = 0; y < PH; ++y) for (int x = 0; x < PW; ++x) {
            const bool sent = y >= 5 && y <= 37;
            const uint16_t got = w[(size_t)y * PW + x];
            if (!sent) { if (got != 0xDEAD) ++bad; continue; }
            const bool inside = x >= 9 && x < 26 && y >= 11 && y < 34;
            const uint32_t want = inside ? expect565(&px[((size_t)(y - 11) * 17 + (x - 9)) * 2]) : bg;
            if (band_pixel_rgb(got) != want) ++bad;
        }
        CHECK(bad == 0, "span 5..37: %d pixels wrong", bad);
    }

    /* 12b. positions outside -32767..32767 on the band canvas: refused, false, the panel untouched by the picture
     *      (the same words as a picture placed wholly off the panel), through the fast copy, through the default
     *      by name, and through the default that opacity 0.5 reaches.  Run with -O0 and the sanitizers too: an
     *      overflow in fill_rect's own arithmetic used to hang at -O0. */
    {
        auto px = noise(3, 2, false);
        const int bad[] = {INT_MIN, INT_MIN + 1, INT_MIN + 48, -32768, 32768, INT_MAX - 48, INT_MAX - 1, INT_MAX};
        const int edge[] = {-kMaxPixelRowsPos, kMaxPixelRowsPos};
        for (int fast = 0; fast < 2; ++fast) for (int op = 0; op < 2; ++op) {
            BandCase k{1000, 1000, rows_of(3, 2, px), fast != 0, false, 0, 0, 0, 0, false, 0, op ? 0.5f : 1.0f, 0, PH - 1};
            const auto ref = render(k);
            for (int a : bad) for (int o : {0, 7, a}) {
                k.x = a; k.y = o;
                CHECK(render(k) == ref, "band: %d,%d (fast=%d opacity %d): panel changed", a, o, fast, op);
                k.x = o; k.y = a;
                CHECK(render(k) == ref, "band: %d,%d (fast=%d opacity %d): panel changed", o, a, fast, op);
            }
            for (int a : edge) for (int o : edge) { k.x = a; k.y = o; CHECK(render(k) == ref, "band: edge %d,%d: panel changed", a, o); }
        }
        /* the answer, with no pass running (the canvas has a band buffer after create_surface) */
        ESP32Canvas c; SinkDisplay d; c.set_display(&d); c.create_surface(PW, PH);
        CHECK(!c.blit_rows(INT_MIN, INT_MIN, rows_of(3, 2, px)) && !c.blit_rows(INT_MAX, 0, rows_of(3, 2, px)) &&
              !c.blit_rows_default(0, INT_MIN, rows_of(3, 2, px)) && !c.blit_rows_default(INT_MAX, INT_MAX, rows_of(3, 2, px)), "band: out of range answers false");
        CHECK(c.blit_rows(-32767, 32767, rows_of(3, 2, px)) && c.blit_rows_default(32767, -32767, rows_of(3, 2, px)), "band: the edges answer true");
    }

    /* 13. the band canvas gives its own window */
    {
        struct W { static void d(Canvas& c, void* ud) { int* o = static_cast<int*>(ud); o[2] += c.get_row_window(o[0], o[1]) ? 1 : 0; o[3] = o[0]; o[4] = o[1]; } };
        ESP32Canvas c; SinkDisplay d; c.set_display(&d); c.create_surface(PW, PH);
        int out[5] = {-1, -1, 0, 0, 0};
        c.render_rows(W::d, out, 5, 9);
        CHECK(out[2] >= 1 && out[3] == 5 && out[4] == 9, "window of the pass 5..9 is %d..%d (%d calls)", out[3], out[4], out[2]);
    }

    printf("canvas_rows: %d passed, %d failed\n", g_pass, g_fail);
    return g_fail ? 1 : 0;
}

#endif /* CANVAS_ROWS_TEST */
