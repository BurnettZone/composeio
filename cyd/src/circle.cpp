/*
 * circle.cpp — Circle widget implementation
 *
 * Port of Python CircleWidget draw behavior to idiomatic embedded C++.
 * Filled and/or stroked circle.
 *
 * Reference: composeio/render/widgets/circle.py
 */

#include "widgets/circle.h"
#include "canvas.h"

#include <algorithm>

/* -------------------------------------------------------------------
 * Construction
 * ------------------------------------------------------------------- */

CircleWidget::CircleWidget(const char* id, float radius)
    : Widget(id, "circle"), _radius(radius) {}

/* -------------------------------------------------------------------
 * Measure
 * ------------------------------------------------------------------- */

Size CircleWidget::measure(const Constraints& constraints) {
    float d = _radius * 2.0f;
    return Size{
        std::min(d, constraints.max_width),
        std::min(d, constraints.max_height)
    };
}

/* -------------------------------------------------------------------
 * Draw — matches Python reference behavior
 * ------------------------------------------------------------------- */

void CircleWidget::draw(Canvas& canvas, const Rect& rect) {
    float ccx = rect.x + rect.w / 2.0f;
    float ccy = rect.y + rect.h / 2.0f;
    float r = std::min(rect.w, rect.h) / 2.0f;

    /* A fully transparent fill or stroke draws nothing: skip the pass (the band canvas walks every pixel of the circle for
     * each band, which is wasted work for an invisible ring). */
    const bool do_fill = _fill_a != 0;
    const bool do_stroke = _has_stroke && _stroke_a != 0;
    if (!do_fill && !do_stroke) return;

    canvas.save();

    /* Fill */
    if (do_fill) {
        canvas.set_fill_color(_fill_r, _fill_g, _fill_b, _fill_a);
        canvas.fill_circle(ccx, ccy, r);
    }

    /* Stroke */
    if (do_stroke) {
        canvas.set_stroke_color(_stroke_r, _stroke_g, _stroke_b, _stroke_a);
        canvas.set_stroke_width(_stroke_width);
        canvas.stroke_circle(ccx, ccy, r);
    }

    canvas.restore();
}
