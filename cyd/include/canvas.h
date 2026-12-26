/*
 * canvas.h — Platform-independent Canvas drawing contract (C++)
 *
 * Spec: [CXC-R-DRAW-CONTRACT]
 *
 * Port of the Python Canvas ABC from composeio/render/canvas.py.
 * Phase 1b: expanded contract for gauge, label, rectangle, circle widgets.
 *
 * All coordinates in logical pixels. Colors in RGB565 for ESP32
 * backend efficiency, but the interface uses RGBA 0-255 for
 * platform independence — the backend converts internally.
 */

#ifndef CANVAS_H
#define CANVAS_H

#include <cstdint>
#include <cstddef>
#include <cstdio>

/* ----- Value types ------------------------------------------------ */

struct Size {
    float width;
    float height;
};

struct TextMetrics {
    float width;
    float height;
    float ascent;
    float descent;
};

struct GradientStop {
    float offset;       /* 0.0 - 1.0 */
    uint8_t r, g, b, a;

    GradientStop() : offset(0), r(0), g(0), b(0), a(255) {}
    GradientStop(float off, uint8_t r_, uint8_t g_, uint8_t b_, uint8_t a_ = 255)
        : offset(off), r(r_), g(g_), b(b_), a(a_) {}
};

/* Maximum gradient stops per call */
static constexpr int kMaxGradientStops = 8;

/* Pixel formats of Canvas::blit_rows (see there).  The names are the same in the Python Canvas. */
enum class PixelFormat : uint8_t {
    Rgb565Be = 1,    /* "rgb565be" */
};
static inline int pixel_format_bytes(PixelFormat f) {
    return f == PixelFormat::Rgb565Be ? 2 : 0;       /* 0: not a format this build knows */
}

/* A picture handed to Canvas::blit_rows: rows of pixels, tightly packed (row stride = w * bytes of the
 * format, no padding), opaque.  A small value, read once by the call: the fields are const, and the canvas
 * keeps nothing of it (no pointer, no copy) after blit_rows returns.  The memory behind `data` stays the
 * caller's, and must stay valid and unchanged until the call returns.
 *
 *   w, h    0 .. kMaxPixelRowsSide.  Zero in either: an empty picture, which is valid and draws nothing.
 *   format  a PixelFormat this build knows.
 *   data    `size` bytes; size >= w * h * bytes of the format (more is allowed, the rest is not read).
 *           May be null only for an empty picture.
 * (The Python PixelRows has no `size`: a bytes-like object knows its own length.) */
static constexpr int kMaxPixelRowsSide = 32767;
struct PixelRows {
    const int w;
    const int h;
    const PixelFormat format;
    const uint8_t* const data;
    const size_t size;
};

/* The one validity rule, the same for every canvas. */
enum class RowsCheck : uint8_t {
    Bad,       /* unknown format, a size below 0 or above kMaxPixelRowsSide, null or too short data, a position outside
                * -kMaxPixelRowsPos .. kMaxPixelRowsPos: draw nothing, answer false */
    Empty,     /* w or h is 0: draw nothing, answer true */
    Ok,
};
/* Where a picture may be put: x and y within -kMaxPixelRowsPos .. kMaxPixelRowsPos (a picture is at most
 * kMaxPixelRowsSide wide, so for the positions given, before any transform, every pixel stays within +-65534 and the
 * arithmetic on them cannot overflow; a very large scale can overflow afterwards, as a plain fill_rect can today). */
static constexpr int kMaxPixelRowsPos = 32767;
static inline RowsCheck check_pixel_rows(const PixelRows& p) {
    const int bpp = pixel_format_bytes(p.format);
    if (bpp == 0) return RowsCheck::Bad;
    if (p.w < 0 || p.h < 0 || p.w > kMaxPixelRowsSide || p.h > kMaxPixelRowsSide) return RowsCheck::Bad;
    if (p.w == 0 || p.h == 0) return RowsCheck::Empty;
    if (!p.data || p.size < (size_t)p.w * (size_t)p.h * (size_t)bpp) return RowsCheck::Bad;
    return RowsCheck::Ok;
}
/* The whole rule of blit_rows: the picture (check_pixel_rows) and where it goes.  A position outside the bound is
 * bad input even for an empty picture, like an unknown format. */
static inline RowsCheck check_blit_rows(int x, int y, const PixelRows& p) {
    if (x < -kMaxPixelRowsPos || x > kMaxPixelRowsPos || y < -kMaxPixelRowsPos || y > kMaxPixelRowsPos)
        return RowsCheck::Bad;
    return check_pixel_rows(p);
}

/* Opaque backend image handle (returned by decode_image).
 * The concrete backend defines what it points at (decoded pixel
 * buffer, skia.Image, …).  nullptr == not decodable. */
typedef void* ImageHandle;

/* Path command ([CXC-R-DRAW-CONTRACT] draw_path/fill_path; port of the
 * Python PathCommand).  (x, y) is the end point; Quad uses (cx1, cy1);
 * Cubic uses both control points; Close ignores all coordinates. */
struct PathCommand {
    enum class Op : uint8_t { Move, Line, Quad, Cubic, Close };
    Op op;
    float x = 0, y = 0;
    float cx1 = 0, cy1 = 0;
    float cx2 = 0, cy2 = 0;

    static PathCommand move(float x, float y) {
        PathCommand c; c.op = Op::Move; c.x = x; c.y = y; return c;
    }
    static PathCommand line(float x, float y) {
        PathCommand c; c.op = Op::Line; c.x = x; c.y = y; return c;
    }
    static PathCommand quad(float cx, float cy, float x, float y) {
        PathCommand c; c.op = Op::Quad; c.cx1 = cx; c.cy1 = cy;
        c.x = x; c.y = y; return c;
    }
    static PathCommand cubic(float c1x, float c1y, float c2x, float c2y,
                             float x, float y) {
        PathCommand c; c.op = Op::Cubic; c.cx1 = c1x; c.cy1 = c1y;
        c.cx2 = c2x; c.cy2 = c2y; c.x = x; c.y = y; return c;
    }
    static PathCommand close() {
        PathCommand c; c.op = Op::Close; return c;
    }
};

/* Fill rule for fill_path / clip_path ([CXC-R-DRAW-FILL-RULE]; Python
 * ABC parity: the strings "nonzero" / "evenodd"). */
enum class FillRule : uint8_t { NonZero, EvenOdd };

/* One-time contract warning ([CXC-R-DRAW-PRIMITIVES-ENVELOPE]: a missing
 * primitive degrades and warns ONCE per process; it never aborts the
 * frame).  `flag` is the caller's static once-latch. */
inline void cxc_warn_once(bool& flag, const char* msg) {
    if (flag) return;
    flag = true;
    std::printf("[CXC-R-DRAW] %s\n", msg);
}

/* ----- Abstract Canvas interface ---------------------------------- */

class Canvas {
public:
    virtual ~Canvas() = default;

    /* -- Geometry -------------------------------------------------- */

    virtual void fill_rect(float x, float y, float w, float h) = 0;
    virtual void stroke_rect(float x, float y, float w, float h) = 0;
    virtual void fill_circle(float cx, float cy, float r) = 0;
    virtual void stroke_circle(float cx, float cy, float r) = 0;

    /* Rounded rectangles */
    virtual void fill_round_rect(float x, float y, float w, float h,
                                 float radius) = 0;
    virtual void stroke_round_rect(float x, float y, float w, float h,
                                   float radius) = 0;

    /* Arcs — angles in radians.  fill_arc fills the pie sector
     * ([CXC-R-DRAW-CONTRACT]; landed on this tier in M5). */
    virtual void stroke_arc(float cx, float cy, float r,
                            float start_angle, float end_angle) = 0;
    virtual void fill_arc(float cx, float cy, float r,
                          float start_angle, float end_angle) = 0;

    /* Line */
    virtual void draw_line(float x1, float y1, float x2, float y2) = 0;

    /* Paths ([CXC-R-DRAW-CONTRACT]; landed on this tier in M5).
     * fill_path uses even-odd winding across subpaths. */
    virtual void draw_path(const PathCommand* cmds, int count) = 0;
    virtual void fill_path(const PathCommand* cmds, int count) = 0;

    /* fill_path with a fill rule ([CXC-R-DRAW-FILL-RULE]).  The DEFAULT is
     * the DECLARED DEGRADATION of [CXC-R-DRAW-PRIMITIVES-ENVELOPE]: fill
     * with the backend's native rule (native_fill_rule(); the CYD and
     * Qualia scanline fillers are even-odd only, so on those tiers a
     * NONZERO request is the one that degrades), warning once when the
     * requested rule differs from the native one.  A backend that
     * implements both rules overrides this. */
    virtual FillRule native_fill_rule() const { return FillRule::EvenOdd; }
    virtual void fill_path(const PathCommand* cmds, int count, FillRule rule) {
        static bool warned = false;
        if (rule != native_fill_rule())
            cxc_warn_once(warned, "fill_path rule ignored (native rule used)");
        fill_path(cmds, count);
    }

    /* -- Style State ----------------------------------------------- */

    virtual void set_fill_color(uint8_t r, uint8_t g, uint8_t b, uint8_t a = 255) = 0;
    virtual void set_stroke_color(uint8_t r, uint8_t g, uint8_t b, uint8_t a = 255) = 0;
    virtual void set_stroke_width(float w) = 0;

    virtual void set_linear_gradient(float x1, float y1, float x2, float y2,
                                     const GradientStop* stops, int count) = 0;
    virtual void set_radial_gradient(float cx, float cy, float radius,
                                     const GradientStop* stops, int count) = 0;

    virtual void set_shadow(float offset_x, float offset_y,
                            float blur,
                            uint8_t r, uint8_t g, uint8_t b, uint8_t a) = 0;
    virtual void clear_shadow() = 0;

    /* Global opacity multiplier 0.0-1.0 (contract style-state op;
     * declared 2026-07-06 with the transform ops below — see the
     * [CXC-R-DRAW] change record in 12-composeux-render-engine.lts). */
    virtual void set_opacity(float a) = 0;

    /* -- Transform & Clip ------------------------------------------
     *
     * translate/rotate/scale were declared here 2026-07-06 for the
     * [SPEC:CXC-BIND] bindable-transform pass (rotation/scale widget
     * attributes; the dradis sweep).  They were ALWAYS part of the
     * normative [CXC-R-DRAW-CONTRACT] table and the Python ABC — this
     * closes the C++ port's lockstep gap, following the decode_image
     * precedent: the contract defines the SEAM, not the feature
     * inventory.  ESP32Canvas stubs them as documented no-ops (a
     * band-renderer raster transform is M5+ work; transform-bound
     * widgets degrade to their untransformed draw on this tier —
     * CYD is POC-priority per the roadmap). Angle in radians. */

    /* save() keeps the style (colours, stroke, gradient, shadow, font, opacity), the clip and the transform
     * on a stack; restore() puts back the last one kept.  The embedded canvases keep 8 levels (kMaxStateDepth).
     * A save() with the stack full CANNOT keep anything: it is only counted, and the restore() that matches it
     * pops nothing, so the levels below stay the caller's and the two always pair.  What the caller changes
     * between such a save() and its restore() is NOT undone: it stays changed afterwards.  A restore() with no
     * save() to match does nothing.  A new pass starts with an empty stack. */
    virtual void save() = 0;
    virtual void restore() = 0;
    virtual void translate(float dx, float dy) = 0;
    virtual void rotate(float angle) = 0;
    virtual void scale(float sx, float sy) = 0;
    virtual void clip_rect(float x, float y, float w, float h) = 0;

    /* Rounded-rectangle clip ([CXC-R-DRAW-CONTRACT]; Python ABC parity —
     * canvas.py clip_round_rect).  The DEFAULT falls back to the
     * axis-aligned clip_rect (square corners); a backend with a
     * rounded-clip raster overrides it (ESP32Canvas does — the band
     * renderer's rounded-corner SDF test).  This closes the C++/Python
     * contract lockstep gap the gauge `bar`/fader fill requires to round
     * the fill's bottom corners against the track channel — same seam-
     * completion precedent as decode_image / the transform ops. */
    virtual void clip_round_rect(float x, float y, float w, float h,
                                 float radius) { (void)radius; clip_rect(x, y, w, h); }

    /* Clip to an arbitrary path ([CXC-R-DRAW-CLIP-PATH]).  The DEFAULT is
     * the DECLARED DEGRADATION: clip_rect to the path's bounding box
     * (control points included), warning once.  An EMPTY command list is
     * an EMPTY clip (nothing draws until restore()), never "no clip". */
    virtual void clip_path(const PathCommand* cmds, int count,
                           FillRule rule = FillRule::NonZero) {
        static bool warned = false;
        (void)rule;
        cxc_warn_once(warned, "clip_path degraded to its bounding box");
        bool any = false;
        float x0 = 0, y0 = 0, x1 = 0, y1 = 0;
        for (int i = 0; i < count; i++) {
            const PathCommand& c = cmds[i];
            if (c.op == PathCommand::Op::Close) continue;
            float px[3] = {c.x, c.cx1, c.cx2};
            float py[3] = {c.y, c.cy1, c.cy2};
            int np = c.op == PathCommand::Op::Cubic ? 3
                   : c.op == PathCommand::Op::Quad ? 2 : 1;
            for (int k = 0; k < np; k++) {
                if (!any) { x0 = x1 = px[k]; y0 = y1 = py[k]; any = true; }
                if (px[k] < x0) x0 = px[k];
                if (px[k] > x1) x1 = px[k];
                if (py[k] < y0) y0 = py[k];
                if (py[k] > y1) y1 = py[k];
            }
        }
        if (!any || x1 <= x0 || y1 <= y0) { clip_rect(0, 0, 0, 0); return; }
        clip_rect(x0, y0, x1 - x0, y1 - y0);
    }

    /* Group opacity ([CXC-R-DRAW-SAVE-LAYER]): push state and composite
     * everything until the matching restore() as ONE unit at `alpha`.
     * The DEFAULT is the DECLARED DEGRADATION: save() then multiply alpha
     * into the opacity of every subsequent paint (per-paint alpha; the
     * save stack restores it), warning once.  Overlapping children then
     * bleed during a fade.  get_opacity() lets nested degraded layers
     * multiply; a backend whose state carries opacity overrides it. */
    virtual float get_opacity() const { return 1.0f; }
    virtual void save_layer(float alpha) {
        static bool warned = false;
        cxc_warn_once(warned, "save_layer degraded to per-paint alpha");
        if (!(alpha >= 0.0f)) alpha = (alpha < 0.0f) ? 0.0f : 1.0f; /* NaN -> 1 */
        if (alpha > 1.0f) alpha = 1.0f;
        float base = get_opacity();
        save();
        if (alpha < 1.0f) set_opacity(base * alpha);
    }

    /* -- Pattern shader ([CXC-R-DRAW-PATTERN-SHADER]) ------------------
     * Python ABC parity: begin_pattern(w, h) records the following calls
     * into one w x h tile; end_pattern() returns a handle;
     * set_pattern_shader(handle, x, y, m[6]) makes it the fill paint
     * (m = SVG matrix(a b c d e f) order, pattern space -> user space).
     * The embedded tiers carry NO display-list recorder, so the DEFAULT
     * here is a null pattern: begin_pattern warns once and records
     * nothing, end_pattern returns nullptr, and set_pattern_shader is a
     * no-op (fills keep the current colour).  NOT the per-cell replay
     * degradation the spec states (that needs a recorder): a known gap
     * of these tiers, and no CYD front-end emits a pattern today. */
    virtual void begin_pattern(float w, float h) {
        static bool warned = false;
        (void)w; (void)h;
        cxc_warn_once(warned, "pattern shader not available on this tier");
    }
    virtual const void* end_pattern() { return nullptr; }
    virtual void set_pattern_shader(const void* pattern, float x, float y,
                                    const float m[6]) {
        (void)pattern; (void)x; (void)y; (void)m;
    }

    /* -- Text ------------------------------------------------------ */

    virtual void set_font(const char* family, float size, const char* weight = "regular") = 0;
    virtual void draw_text(const char* text, float x, float y, const char* align = "left") = 0;
    virtual TextMetrics measure_text(const char* text) = 0;

    /* -- Image ------------------------------------------------------
     *
     * decode_image was promoted to the contract 2026-07-06 (see the
     * [CXC-R-DRAW] change record in 12-composeux-render-engine.lts):
     * the platform-independent AssetManager fetches bytes itself and
     * needs the Layer-1 codec without a URI.  Returns nullptr when
     * the bytes are not decodable — callers render a fallback.
     * (draw_image/load_image remain M5 work on this backend; this is
     * the codec seam only, kept in lockstep with the Python ABC.)
     */

    virtual ImageHandle decode_image(const uint8_t* data, size_t len) = 0;

    /* Draw a decoded image scaled to the destination rect
     * ([CXC-R-DRAW-CONTRACT] draw_image; landed on this tier in M5 —
     * nearest-neighbor scaling, per-pixel alpha honored). */
    virtual void draw_image(ImageHandle handle, float x, float y,
                            float w, float h) = 0;

    /* Release a decode_image handle (C++-only lifecycle op; Python
     * backends garbage-collect).  Safe on nullptr. */
    virtual void free_image(ImageHandle handle) = 0;

    /* -- Row window and raw row blit --
     *
     * One call hands finished pixel rows to the canvas, and a second says which rows the current pass keeps.
     * Both have a GENERIC default here, so that every backend draws such a picture correctly, only slower; a
     * backend that can do better overrides.
     *
     *   get_row_window(lo, hi)
     *       the inclusive scene rows the current pass keeps.  A BANDED backend (the ESP32 band canvas)
     *       answers its band; the default answers the whole surface, 0 .. height-1.  false: this backend
     *       cannot tell (a surface with no rows).  It tells a caller which rows it need not produce;
     *       blit_rows itself needs no window from the caller.
     *   blit_rows(x, y, rows)
     *       draws the PixelRows `rows` (see there) with its top left pixel at (x, y), one unit square a
     *       pixel, under the current clip, transform and opacity exactly as fill_rect would draw them.
     *       The picture is opaque, with no gradient or shadow of its own; set_opacity (global alpha)
     *       blends it with what is below.
     *       x and y may be negative or beyond the surface, up to kMaxPixelRowsPos (32767) either way: what
     *       falls outside the surface or the clip is not drawn, and the rest is.  A position further out is bad
     *       input.  A backend whose row window is narrower than the surface drops the rows outside it in its own
     *       fill_rect, which the default draws through.
     *       Bad input (check_blit_rows: RowsCheck::Bad) draws nothing, before any fill_rect, and returns false; an
     *       empty picture draws nothing and returns true; anything else returns true.
     *       On the two embedded canvases in this tree (ESP32Canvas, QualiaCanvas) blit_rows leaves the caller's
     *       state (fill colour, shadow, gradient, clip, transform, opacity) and its save stack as they were, at every
     *       save depth.  A canvas that inherits the default keeps that promise only up to kMaxStateDepth (8) saved
     *       levels, not beyond.
     *       The default draws runs of equal pixels with fill_rect().
     *
     * Formats (the list grows; a canvas answers false for one it does not know):
     *   PixelFormat::Rgb565Be  "rgb565be": 16 bits a pixel, red 5 / green 6 / blue 5, the high byte FIRST in
     *                          memory (the panel's byte order).  data holds bytes, whatever the host's own
     *                          byte order.  Shown with each channel spread to 8 bits (r = r5 << 3 | r5 >> 2). */
    virtual bool get_row_window(int& lo, int& hi) {
        const Size sz = get_surface_size();
        if (sz.height < 1.0f) return false;
        lo = 0;
        hi = (int)sz.height - 1;
        return true;
    }
    virtual bool blit_rows(int x, int y, const PixelRows& rows) {
        return blit_rows_default(x, y, rows);
    }

protected:
    /* The generic implementation, callable by an override for a case it does not speed up.  It draws between
     * save() and restore(), so it leaves the state as it was exactly as far as the save stack reaches: on a
     * canvas whose stack is full, save() keeps nothing (see save()), and what the default changed (fill colour,
     * shadow, gradient) stays changed.  A canvas with such a limit therefore keeps its own state in a local
     * variable around this call (ESP32Canvas::blit_rows and QualiaCanvas::blit_rows do).  Called directly on
     * a canvas whose stack is full, it cannot keep the state: that is why it is not public. */
    bool blit_rows_default(int x, int y, const PixelRows& rows);

public:

    /* -- Surface --------------------------------------------------- */

    virtual void create_surface(int width, int height) = 0;
    virtual void present() = 0;
    virtual Size get_surface_size() = 0;
};

/* The generic blit_rows: runs of equal pixels drawn with fill_rect().  Correct on every backend that can fill
 * a rectangle (clip, transform, opacity and surface limits are the backend's own); slow, one call per run.  It
 * does not look at the row window: a rectangle outside the pass is the backend's to drop, and a window in scene
 * rows cannot be compared with rows in a transformed space. */
inline bool Canvas::blit_rows_default(int x, int y, const PixelRows& rows) {
    const RowsCheck chk = check_blit_rows(x, y, rows);
    if (chk != RowsCheck::Ok) return chk == RowsCheck::Empty;
    const size_t stride = (size_t)rows.w * (size_t)pixel_format_bytes(rows.format);
    save();
    clear_shadow();                              /* a shadow set by the caller is not the picture's */
    for (int row = 0; row < rows.h; ++row) {
        const uint8_t* p = rows.data + (size_t)row * stride;
        int col = 0;
        while (col < rows.w) {
            const uint8_t b0 = p[col * 2], b1 = p[col * 2 + 1];
            int run = 1;
            while (col + run < rows.w && p[(col + run) * 2] == b0 && p[(col + run) * 2 + 1] == b1) ++run;
            const unsigned v = ((unsigned)b0 << 8) | b1;                 /* RGB565, high byte first */
            uint8_t r = (uint8_t)((v >> 8) & 0xF8), g = (uint8_t)((v >> 3) & 0xFC), b = (uint8_t)((v << 3) & 0xF8);
            r |= r >> 5; g |= g >> 6; b |= b >> 5;
            set_fill_color(r, g, b, 255);
            fill_rect((float)x + (float)col, (float)y + (float)row, (float)run, 1.0f);
            col += run;
        }
    }
    restore();
    return true;
}

#endif /* CANVAS_H */
