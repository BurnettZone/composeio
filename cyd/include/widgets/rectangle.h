/*
 * rectangle.h — Rectangle widget for ComposeUX embedded rendering
 *
 * Port of the Python RectangleWidget from composeio/render/widgets/rectangle.py.
 * Filled and/or stroked rectangle with optional corner radius.
 *
 * Uses ONLY the abstract Canvas contract — no platform imports.
 */

#ifndef WIDGETS_RECTANGLE_H
#define WIDGETS_RECTANGLE_H

#include "widget.h"
#include <cstdint>

class RectangleWidget : public Widget {
public:
    RectangleWidget(const char* id,
                    float width = 100.0f,
                    float height = 60.0f);

    /* Setters */
    void set_fill_color(uint8_t r, uint8_t g, uint8_t b, uint8_t a = 255) {
        _fill_r = r; _fill_g = g; _fill_b = b; _fill_a = a;
    }
    void set_stroke_color(uint8_t r, uint8_t g, uint8_t b, uint8_t a = 255) {
        _stroke_r = r; _stroke_g = g; _stroke_b = b; _stroke_a = a;
        _has_stroke = true;
    }
    void clear_stroke() { _has_stroke = false; }          /* no stroke, as built without stroke_color */
    void fill_rgba(uint8_t out[4]) const { out[0] = _fill_r; out[1] = _fill_g; out[2] = _fill_b; out[3] = _fill_a; }
    void set_stroke_width(float w) { _stroke_width = w; }
    void set_corner_radius(float r) { _corner_radius = r; }

    /* -- Widget interface ------------------------------------------ */
    Size measure(const Constraints& constraints) override;
    void draw(Canvas& canvas, const Rect& rect) override;

private:
    float _rect_width;
    float _rect_height;
    float _corner_radius = 0.0f;
    float _stroke_width = 1.0f;

    uint8_t _fill_r = 0x26, _fill_g = 0xA6, _fill_b = 0x9A, _fill_a = 255;
    uint8_t _stroke_r = 0, _stroke_g = 0, _stroke_b = 0, _stroke_a = 255;
    bool _has_stroke = false;
};

#endif /* WIDGETS_RECTANGLE_H */
