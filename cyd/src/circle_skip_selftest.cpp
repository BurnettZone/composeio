/* Host test (env native_circle_skip): a circle whose fill or stroke is fully transparent draws nothing for it.
 * A ring around a picture is transparent most of the time and is laid over every band of the picture; the band
 * canvas used to walk the circle's pixels for nothing in every band of every frame. */
#include "canvas.h"
#include "widgets/circle.h"
#include <cstdio>
#include <cstdint>

class CountCanvas : public Canvas {
public:
    int fill_circles = 0, stroke_circles = 0;
    uint8_t fa = 255, sa = 255;
    void fill_circle(float, float, float) override { ++fill_circles; }
    void stroke_circle(float, float, float) override { ++stroke_circles; }
    void set_fill_color(uint8_t, uint8_t, uint8_t, uint8_t a) override { fa = a; }
    void set_stroke_color(uint8_t, uint8_t, uint8_t, uint8_t a) override { sa = a; }
    Size get_surface_size() override { return Size{360, 360}; }
    void fill_rect(float, float, float, float) override {}
    void stroke_rect(float, float, float, float) override {}
    void fill_round_rect(float, float, float, float, float) override {}
    void stroke_round_rect(float, float, float, float, float) override {}
    void stroke_arc(float, float, float, float, float) override {}
    void fill_arc(float, float, float, float, float) override {}
    void draw_line(float, float, float, float) override {}
    void draw_path(const PathCommand*, int) override {}
    void fill_path(const PathCommand*, int) override {}
    void set_stroke_width(float) override {}
    void set_linear_gradient(float, float, float, float, const GradientStop*, int) override {}
    void set_radial_gradient(float, float, float, const GradientStop*, int) override {}
    void set_shadow(float, float, float, uint8_t, uint8_t, uint8_t, uint8_t) override {}
    void clear_shadow() override {}
    void set_opacity(float) override {}
    void translate(float, float) override {}
    void rotate(float) override {}
    void scale(float, float) override {}
    void clip_rect(float, float, float, float) override {}
    void save() override {}
    void restore() override {}
    TextMetrics measure_text(const char*) override { return TextMetrics{0, 0, 0, 0}; }
    void set_font(const char*, float, const char*) override {}
    void draw_text(const char*, float, float, const char*) override {}
    ImageHandle decode_image(const uint8_t*, size_t) override { return nullptr; }
    void draw_image(ImageHandle, float, float, float, float) override {}
    void free_image(ImageHandle) override {}
    void create_surface(int, int) override {}
    void present() override {}
};

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

static void run(uint8_t fill_a, bool stroke, uint8_t stroke_a, int want_fill, int want_stroke) {
    CircleWidget c("c", 100);
    c.set_fill_color(1, 2, 3, fill_a);
    if (stroke) { c.set_stroke_color(4, 5, 6, stroke_a); c.set_stroke_width(6); }
    CountCanvas cv;
    c.draw(cv, Rect{3, 3, 354, 354});
    CHECK(cv.fill_circles == want_fill);
    CHECK(cv.stroke_circles == want_stroke);
}

int main() {
    run(255, false, 0, 1, 0);        /* opaque fill, no stroke: as before */
    run(255, true, 255, 1, 1);       /* both visible: as before */
    run(128, true, 128, 1, 1);       /* half transparent is still drawn */
    run(1, true, 1, 1, 1);           /* alpha 1 is still drawn */
    run(0, true, 255, 0, 1);         /* transparent fill: no fill pass, the stroke stays */
    run(0, true, 0, 0, 0);           /* a ring around a picture when no alarm is open: nothing at all */
    run(0, false, 0, 0, 0);
    run(255, true, 0, 1, 0);         /* an invisible stroke is skipped */
    printf(fails ? "circle_skip: %d FAILED\n" : "circle_skip: all pass\n", fails);
    return fails ? 1 : 0;
}
