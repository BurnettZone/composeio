"""
Canvas.blit_rows and Canvas.get_row_window on the Python tier: the generic default, drawn on a real backend (Skia).

The picture is one small frozen value, PixelRows(w, h, format, data).  This file checks, for the default:

  * the pixels, pixel for pixel, for odd and even widths, runs and noise, at places partly or wholly outside;
  * the rgb565be byte order (the high byte first) and the spread of the 5/6-bit channels to 8 bits;
  * the current clip, transform and global opacity apply as for fill_rect; a shadow set by the caller does not
    show; the caller's colour and save stack are as they were;
  * bad input (a bad picture, or x or y outside -32767..32767) draws nothing, answers False and never raises, before
    any arithmetic on x or y; an empty picture answers True;
  * an x or y that is not an int (None, a str, a float, a bool) is the caller's error and raises TypeError, before
    anything is drawn, saved or read, so the canvas is as it was; numpy integers are ints;
  * the caller's fill colour, shadow and gradient are as they were after a blit on the Skia canvas, checked by drawing
    with them and comparing pixels, also when a draw call fails half way;
  * the golden picture hashes to the value the C++ test (cyd/src/canvas_rows_selftest.cpp) holds, so the C++
    default, the C++ band canvas and this Python default give the same pixels.
"""

from __future__ import annotations

import array
import dataclasses
import os
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PY_ROOT = os.path.abspath(os.path.join(HERE, os.pardir, os.pardir))
if PY_ROOT not in sys.path:
    sys.path.insert(0, PY_ROOT)

import skia

from composeio.render.canvas import (Canvas, GradientStop, MAX_PIXEL_ROWS_SIDE, PIXEL_RGB565BE, PixelRows,
                                     MAX_PIXEL_ROWS_POS, ROWS_BAD, ROWS_EMPTY, ROWS_OK, check_pixel_rows)
from composeio.render.skia_backend import SkiaCanvas

W, H = 64, 48
GOLDEN_HASH = 0x876DB95B6B0EF456        # the same constant as kGoldenHash in cyd/src/canvas_rows_selftest.cpp


# ---- helpers ---------------------------------------------------------------------------------------------------

def to565be(rgb: np.ndarray) -> bytes:
    a = rgb.astype(np.uint16)
    v = ((a[:, :, 0] >> 3) << 11) | ((a[:, :, 1] >> 2) << 5) | (a[:, :, 2] >> 3)
    return ((v >> 8) | (v << 8)).astype("<u2").tobytes()


def expand(rgb: np.ndarray) -> np.ndarray:
    """what a canvas shows for those 565 pixels: the 5/6-bit channels spread to 8 bits"""
    a = rgb.astype(np.uint16)
    r, g, b = a[:, :, 0] & 0xF8, a[:, :, 1] & 0xFC, a[:, :, 2] & 0xF8
    return np.stack([r | r >> 5, g | g >> 6, b | b >> 5], axis=2).astype(np.uint8)


def make_canvas(w=W, h=H, canvas_class=SkiaCanvas) -> SkiaCanvas:
    c = canvas_class()
    c.create_surface(w, h)
    c.set_fill_color(0, 0, 0, 255)
    c.fill_rect(0, 0, w, h)
    return c


def rgb_of(c: SkiaCanvas) -> np.ndarray:
    return c._surface.makeImageSnapshot().toarray(colorType=skia.ColorType.kRGBA_8888_ColorType)[:, :, :3]


def noise(w, h, seed, runs=False):
    rng = np.random.default_rng(seed)
    a = rng.integers(0, 256, size=(h, w, 3), dtype=np.uint8)
    if runs:
        a[:, 1::2] = a[:, 0::2][:, : a[:, 1::2].shape[1]]
    return a


def rows565(rgb: np.ndarray) -> PixelRows:
    h, w = rgb.shape[:2]
    return PixelRows(w, h, PIXEL_RGB565BE, to565be(rgb))


def placed(canvas_w, canvas_h, x, y, rgb) -> np.ndarray:
    """what the canvas must show: the expanded picture at (x, y), black elsewhere, cut at the canvas edge"""
    want = np.zeros((canvas_h, canvas_w, 3), dtype=np.uint8)
    e = expand(rgb)
    for yy in range(e.shape[0]):
        for xx in range(e.shape[1]):
            X, Y = x + xx, y + yy
            if 0 <= X < canvas_w and 0 <= Y < canvas_h:
                want[Y, X] = e[yy, xx]
    return want


# ---- the pixels ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("w,h", [(1, 1), (7, 5), (20, 11), (64, 48), (33, 1), (1, 47), (3, 3), (65, 49)])
@pytest.mark.parametrize("at", [(0, 0), (3, 2), (10, 9), (-5, -4), (60, 44), (-100, 0), (0, 100), (64, 0)])
@pytest.mark.parametrize("runs", [False, True])
def test_default_reproduces_the_pixels(w, h, at, runs):
    c = make_canvas()
    px = noise(w, h, w * 31 + h, runs)
    assert c.blit_rows(at[0], at[1], rows565(px)) is True
    assert np.array_equal(rgb_of(c), placed(W, H, at[0], at[1], px))


def test_byte_order_is_high_byte_first_and_channels_spread():
    c = make_canvas(4, 1)
    data = bytes([0xF8, 0x00, 0x07, 0xE0, 0x00, 0x1F, 0xFF, 0xFF])
    assert c.blit_rows(0, 0, PixelRows(4, 1, PIXEL_RGB565BE, data))
    assert [tuple(p) for p in rgb_of(c)[0]] == [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)]
    c = make_canvas(1, 1)
    c.blit_rows(0, 0, PixelRows(1, 1, PIXEL_RGB565BE, bytes([0x12, 0x34])))     # 0x1234: r 2, g 0x11, b 0x14
    assert tuple(rgb_of(c)[0, 0]) == (0x10 | 0x10 >> 5, 0x44 | 0x44 >> 6, 0xA0 | 0xA0 >> 5)


def test_pixel_rows_is_a_frozen_value():
    r = PixelRows(1, 1, PIXEL_RGB565BE, b"\x00\x00")
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.w = 2                                                # type: ignore[misc]
    assert [f.name for f in dataclasses.fields(PixelRows)] == ["w", "h", "format", "data"]


@pytest.mark.parametrize("make", [bytes, bytearray, memoryview,
                                  lambda b: np.frombuffer(b, dtype=np.uint8),
                                  lambda b: memoryview(b).cast("B")])
def test_data_may_be_any_bytes_like_object(make):
    px = noise(5, 3, 9)
    c = make_canvas()
    assert c.blit_rows(1, 1, PixelRows(5, 3, PIXEL_RGB565BE, make(to565be(px)))) is True
    assert np.array_equal(rgb_of(c), placed(W, H, 1, 1, px))


def test_data_longer_than_needed_is_allowed_and_the_rest_not_read():
    px = noise(5, 3, 9)
    c = make_canvas()
    assert c.blit_rows(0, 0, PixelRows(5, 3, PIXEL_RGB565BE, to565be(px) + bytes([0xFF]) * 40))
    assert np.array_equal(rgb_of(c), placed(W, H, 0, 0, px))


# ---- the window ------------------------------------------------------------------------------------------------

def test_default_window_is_the_whole_surface():
    assert make_canvas(64, 48).get_row_window() == (0, 47)


def test_a_surface_with_no_rows_cannot_tell():
    class Flat(SkiaCanvas):
        def get_surface_size(self):
            return type("S", (), {"width": 5, "height": 0})()
    c = Flat()
    c.create_surface(4, 4)
    assert c.get_row_window() is None


def test_a_banded_canvas_drops_the_rows_outside_its_window():
    class Banded(SkiaCanvas):
        lo, hi = 10, 19

        def get_row_window(self):
            return (self.lo, self.hi)

        def fill_rect(self, x, y, w, h):               # what a banded backend does: its fill drops the rows outside
            if self.lo <= y <= self.hi:
                super().fill_rect(x, y, w, h)

    c = make_canvas(canvas_class=Banded)
    px = noise(64, 48, 5)
    assert c.blit_rows(0, 0, rows565(px)) is True
    got, e = rgb_of(c), expand(px)
    assert np.array_equal(got[10:20], e[10:20])
    assert not got[:10].any() and not got[20:].any()


# ---- the current clip, transform, opacity, shadow ----------------------------------------------------------------

def test_the_current_clip_applies():
    c = make_canvas()
    px = noise(20, 12, 4, True)
    c.save()
    c.clip_rect(5, 3, 10, 6)
    c.blit_rows(2, 1, rows565(px))
    c.restore()
    want = placed(W, H, 2, 1, px)
    keep = np.zeros((H, W), dtype=bool)
    keep[3:9, 5:15] = True
    want[~keep] = 0
    assert np.array_equal(rgb_of(c), want)


def test_the_current_translate_and_scale_apply():
    c = make_canvas()
    px = noise(6, 4, 8)
    c.save()
    c.translate(7, 5)
    c.blit_rows(1, 2, rows565(px))
    c.restore()
    assert np.array_equal(rgb_of(c), placed(W, H, 8, 7, px))
    c = make_canvas()
    c.save()
    c.scale(2, 2)
    c.blit_rows(3, 2, rows565(px))
    c.restore()
    big = np.repeat(np.repeat(px, 2, axis=0), 2, axis=1)
    assert np.array_equal(rgb_of(c), placed(W, H, 6, 4, big))


def test_global_opacity_blends_the_picture_as_fill_rect_would():
    px = noise(9, 7, 3)
    under = (200, 100, 50, 255)

    def drawn(by_blit):
        c = make_canvas()
        c.set_fill_color(*under)
        c.fill_rect(0, 0, W, H)
        c.set_opacity(0.5)
        if by_blit:
            c.blit_rows(4, 5, rows565(px))
        else:
            e = expand(px)
            for yy in range(7):
                for xx in range(9):
                    c.set_fill_color(int(e[yy, xx, 0]), int(e[yy, xx, 1]), int(e[yy, xx, 2]), 255)
                    c.fill_rect(4 + xx, 5 + yy, 1, 1)
        return rgb_of(c)

    got, want = drawn(True), drawn(False)
    assert np.array_equal(got, want)
    assert not np.array_equal(got[5:12, 4:13], expand(px))        # it did blend: the picture alone is not what shows


class PaintSaving(SkiaCanvas):
    """a backend whose save()/restore() cover the paint state too, as the Canvas contract says ("style +
    transform"); the Skia canvas keeps only transform and clip there"""

    def save(self):
        self._paint_stack = getattr(self, "_paint_stack", [])
        self._paint_stack.append((skia.Paint(self._fill_paint), self._shadow, self._gradient_paint))
        super().save()

    def restore(self):
        super().restore()
        self._fill_paint, self._shadow, self._gradient_paint = self._paint_stack.pop()


def test_a_shadow_the_caller_set_does_not_show():
    px = noise(8, 6, 2)
    for canvas_class in (SkiaCanvas, PaintSaving):
        c = make_canvas(canvas_class=canvas_class)
        c.set_shadow(6, 6, 0, (255, 0, 0, 255))
        assert c.blit_rows(10, 10, rows565(px)) is True
        assert np.array_equal(rgb_of(c), placed(W, H, 10, 10, px))


def test_a_backend_that_saves_paint_gets_the_callers_shadow_and_colour_back():
    c = make_canvas(canvas_class=PaintSaving)
    c.set_shadow(6, 6, 0, (255, 0, 0, 255))
    c.set_fill_color(9, 8, 7, 255)
    c.blit_rows(10, 10, rows565(noise(8, 6, 2)))
    c.set_fill_color(0, 0, 255, 255)
    c.fill_rect(40, 10, 5, 5)                                      # the caller's shadow is still set
    assert tuple(rgb_of(c)[16, 46]) == (255, 0, 0)
    c.set_fill_color(9, 8, 7, 255)


GRADIENT = [GradientStop(0.0, 255, 0, 0, 255), GradientStop(1.0, 0, 255, 0, 255)]


def callers_paint_drawn(c):
    """draw with whatever paint the caller has: a filled square, which shows colour or gradient and shadow"""
    c.fill_rect(30, 20, 10, 10)
    return rgb_of(c).copy()


def reference_with(setup):
    c = make_canvas()
    setup(c)
    return callers_paint_drawn(c)


def paint_setups():
    def colour(c): c.set_fill_color(9, 80, 200, 255)
    def shadow(c): c.set_fill_color(9, 80, 200, 255); c.set_shadow(6, 6, 0, (255, 0, 0, 255))
    def gradient(c): c.set_linear_gradient(0, 0, W, 0, GRADIENT)
    def gradient_shadow(c): c.set_linear_gradient(0, 0, W, 0, GRADIENT); c.set_shadow(5, 4, 0, (0, 0, 255, 255))
    return [colour, shadow, gradient, gradient_shadow]


@pytest.mark.parametrize("setup", paint_setups())
@pytest.mark.parametrize("depth", [0, 1, 9])
def test_the_skia_canvas_gives_back_the_callers_fill_colour_shadow_and_gradient_after_a_blit(setup, depth):
    c = make_canvas()
    for _ in range(depth):
        c.save()
    setup(c)
    assert c.blit_rows(2, 2, rows565(noise(8, 6, 5))) is True
    got = callers_paint_drawn(c)
    # the same square drawn with a canvas that never saw a blit, on the region the picture did not touch
    want = reference_with(setup)
    assert np.array_equal(got[18:46, 28:50], want[18:46, 28:50])


@pytest.mark.parametrize("setup", paint_setups())
def test_the_callers_paint_is_back_also_when_a_draw_call_fails_half_way(setup):
    class Failing(SkiaCanvas):
        calls = 0

        def fill_rect(self, *a):
            Failing.calls += 1
            if Failing.calls == 3:
                raise RuntimeError("draw failed")
            return super().fill_rect(*a)

    c = make_canvas(canvas_class=Failing)
    setup(c)
    Failing.calls = 0
    with pytest.raises(RuntimeError):
        c.blit_rows(2, 2, rows565(noise(8, 6, 5)))
    Failing.calls = 99
    got = callers_paint_drawn(c)
    want = reference_with(setup)
    assert np.array_equal(got[18:46, 28:50], want[18:46, 28:50])
    assert c._canvas.getSaveCount() == 1                             # the save stack is as it was


def test_a_blit_that_is_refused_leaves_the_paint_too():
    c = make_canvas()
    c.set_linear_gradient(0, 0, W, 0, GRADIENT)
    c.set_shadow(5, 4, 0, (0, 0, 255, 255))
    assert c.blit_rows(40000, 0, rows565(noise(2, 2, 1))) is False
    assert np.array_equal(callers_paint_drawn(c)[18:46, 28:50], reference_with(paint_setups()[3])[18:46, 28:50])


def test_a_gradient_the_caller_set_is_not_the_pictures():
    px = noise(8, 6, 6)
    c = make_canvas()
    c.set_linear_gradient(0, 0, W, 0, [GradientStop(0.0, 255, 0, 0, 255), GradientStop(1.0, 0, 255, 0, 255)])
    c.blit_rows(3, 3, rows565(px))
    assert np.array_equal(rgb_of(c), placed(W, H, 3, 3, px))


def test_the_save_stack_is_as_it_was():
    c = make_canvas()
    depth = c._canvas.getSaveCount()
    c.blit_rows(0, 0, rows565(noise(8, 8, 1)))
    assert c._canvas.getSaveCount() == depth


# ---- bad input and empty pictures --------------------------------------------------------------------------------

OK_DATA = bytes([0x5A]) * 8


def bad_rows():
    return [
        ("unknown format", PixelRows(2, 2, "yuv420", OK_DATA)),
        ("format not a string", PixelRows(2, 2, 3, OK_DATA)),
        ("format unhashable", PixelRows(2, 2, ["rgb565be"], OK_DATA)),
        ("one byte short", PixelRows(2, 2, PIXEL_RGB565BE, OK_DATA[:-1])),
        ("no data", PixelRows(2, 2, PIXEL_RGB565BE, None)),
        ("empty data", PixelRows(2, 2, PIXEL_RGB565BE, b"")),
        ("data not bytes-like", PixelRows(2, 2, PIXEL_RGB565BE, "abcdefgh")),
        ("data a number", PixelRows(2, 2, PIXEL_RGB565BE, 8)),
        ("data a list", PixelRows(2, 2, PIXEL_RGB565BE, [1] * 8)),
        ("data not contiguous", PixelRows(2, 2, PIXEL_RGB565BE, memoryview(bytes(16))[::2])),
        ("negative width", PixelRows(-1, 2, PIXEL_RGB565BE, OK_DATA)),
        ("negative height", PixelRows(2, -1, PIXEL_RGB565BE, OK_DATA)),
        ("two negatives", PixelRows(-2, -2, PIXEL_RGB565BE, OK_DATA)),
        ("negative and zero", PixelRows(-1, 0, PIXEL_RGB565BE, OK_DATA)),
        ("width over the maximum", PixelRows(MAX_PIXEL_ROWS_SIDE + 1, 1, PIXEL_RGB565BE, bytes(2 * (MAX_PIXEL_ROWS_SIDE + 1)))),
        ("height over the maximum", PixelRows(1, MAX_PIXEL_ROWS_SIDE + 1, PIXEL_RGB565BE, bytes(2 * (MAX_PIXEL_ROWS_SIDE + 1)))),
        ("huge over a small buffer", PixelRows(MAX_PIXEL_ROWS_SIDE, MAX_PIXEL_ROWS_SIDE, PIXEL_RGB565BE, OK_DATA)),
        ("width a float", PixelRows(2.0, 2, PIXEL_RGB565BE, OK_DATA)),
        ("width a string", PixelRows("2", 2, PIXEL_RGB565BE, OK_DATA)),
        ("width a bool", PixelRows(True, 2, PIXEL_RGB565BE, OK_DATA)),
        ("width None", PixelRows(None, 2, PIXEL_RGB565BE, OK_DATA)),
        ("empty of an unknown format", PixelRows(0, 0, "yuv420", None)),
        ("not a PixelRows", (2, 2, PIXEL_RGB565BE, OK_DATA)),
        ("None", None),
    ]


@pytest.mark.parametrize("name,rows", bad_rows(), ids=[n for n, _ in bad_rows()])
def test_bad_input_draws_nothing_answers_false_and_never_raises(name, rows):
    c = make_canvas()
    assert c.blit_rows(0, 0, rows) is False
    assert not rgb_of(c).any()
    assert check_pixel_rows(rows)[0] == ROWS_BAD


@pytest.mark.parametrize("rows", [PixelRows(0, 2, PIXEL_RGB565BE, OK_DATA), PixelRows(2, 0, PIXEL_RGB565BE, OK_DATA),
                                  PixelRows(0, 0, PIXEL_RGB565BE, None), PixelRows(0, 5, PIXEL_RGB565BE, b"")])
def test_an_empty_picture_draws_nothing_and_answers_true(rows):
    c = make_canvas()
    assert c.blit_rows(0, 0, rows) is True
    assert not rgb_of(c).any()
    assert check_pixel_rows(rows)[0] == ROWS_EMPTY


def test_exact_data_is_accepted():
    assert check_pixel_rows(PixelRows(2, 2, PIXEL_RGB565BE, OK_DATA))[0] == ROWS_OK
    assert check_pixel_rows(PixelRows(2, 2, PIXEL_RGB565BE, OK_DATA + b"x"))[0] == ROWS_OK


class CountingFills(SkiaCanvas):
    fills = 0

    def fill_rect(self, *a):
        CountingFills.fills += 1
        return super().fill_rect(*a)


FAR = [2 ** 31 - 1, 2 ** 31, 2 ** 31 + 1, -2 ** 31, -2 ** 31 - 1, -2 ** 31 + 1, -2 ** 31 + 48, 2 ** 31 - 49, 2 ** 40, -2 ** 40, 10 ** 400, -10 ** 400,
       MAX_PIXEL_ROWS_POS + 1, -MAX_PIXEL_ROWS_POS - 1, 32768, -32768]


@pytest.mark.parametrize("far", FAR)
def test_a_position_outside_the_bound_is_bad_input_nothing_drawn_before_any_fill(far):
    px = rows565(noise(2, 2, 1))
    for xy in ((far, 0), (0, far), (far, far), (far, 5), (5, far)):
        CountingFills.fills = 0
        c = make_canvas(canvas_class=CountingFills)
        CountingFills.fills = 0                                    # make_canvas fills the background once
        assert c.blit_rows(*xy, px) is False
        assert c.blit_rows_default(*xy, px) is False                # the default by name: the same
        assert c.blit_rows(*xy, PixelRows(0, 0, PIXEL_RGB565BE, None)) is False      # an empty picture too
        assert c.blit_rows_default(*xy, PixelRows(0, 0, PIXEL_RGB565BE, None)) is False
        assert CountingFills.fills == 0
        assert not rgb_of(c).any()


@pytest.mark.parametrize("edge", [MAX_PIXEL_ROWS_POS, -MAX_PIXEL_ROWS_POS, MAX_PIXEL_ROWS_POS - 1, -MAX_PIXEL_ROWS_POS + 1])
def test_the_edges_of_the_range_are_accepted_and_far_off_the_surface(edge):
    c = make_canvas()
    px = rows565(noise(2, 2, 1))
    for xy in ((edge, 0), (0, edge), (edge, edge)):
        assert c.blit_rows(*xy, px) is True
    assert not rgb_of(c).any()


def test_a_numpy_integer_position_is_taken_as_the_int_it_is():
    c = make_canvas()
    px = noise(2, 2, 3)
    assert c.blit_rows(np.int64(3), np.int32(4), rows565(px)) is True
    assert np.array_equal(rgb_of(c), placed(W, H, 3, 4, px))


WRONG_TYPED = [None, "1", 1.5, 2.0, [1], (1,), b"1", object(), float("nan"), float("inf"), True, False,
               np.float64(3.0), np.bool_(True), 1 + 2j]


@pytest.mark.parametrize("bad", WRONG_TYPED)
def test_a_wrong_typed_position_raises_type_error_and_nothing_is_drawn(bad):
    px = rows565(noise(2, 2, 1))
    for xy in ((bad, 0), (0, bad), (bad, bad), (bad, 40000), (40000, bad), (bad, -40000)):
        for call in ("blit_rows", "blit_rows_default"):
            for pic in (px, PixelRows(0, 0, PIXEL_RGB565BE, None), PixelRows(2, 2, "yuv420", OK_DATA), None):
                CountingFills.fills = 0
                c = make_canvas(canvas_class=CountingFills)
                CountingFills.fills = 0
                with pytest.raises(TypeError):
                    getattr(c, call)(*xy, pic)
                assert CountingFills.fills == 0
                assert not rgb_of(c).any()


def test_a_wrong_type_wins_over_a_position_out_of_range_and_a_bad_picture_is_not_a_type_error():
    c = make_canvas()
    with pytest.raises(TypeError):
        c.blit_rows(None, 2 ** 40, rows565(noise(2, 2, 1)))
    with pytest.raises(TypeError):
        c.blit_rows(2 ** 40, 1.5, rows565(noise(2, 2, 1)))
    assert c.blit_rows(2 ** 40, 0, None) is False                     # out of range and a bad picture: False
    assert c.blit_rows(0, 0, PixelRows(2, 2, "yuv420", OK_DATA)) is False
    assert c.blit_rows(0, 0, "not a picture") is False


class PaintSpy:
    """stands in for the fill paint and records every call the canvas makes on it"""

    def __init__(self, real):
        self.real, self.calls = real, []

    def __getattr__(self, name):
        self.calls.append(name)
        return getattr(self.real, name)


@pytest.mark.parametrize("call", ["blit_rows", "blit_rows_default"])
@pytest.mark.parametrize("bad", [None, 1.5, "1", True])
def test_a_type_error_leaves_the_skia_canvas_untouched(call, bad):
    saves = []

    class Watched(SkiaCanvas):
        def save(self):
            saves.append(1)
            return super().save()

    c = make_canvas(canvas_class=Watched)
    c.set_linear_gradient(0, 0, W, 0, GRADIENT)
    c.set_shadow(5, 4, 0, (0, 0, 255, 255))
    before = (c._gradient_paint, c._pattern_paint, c._shadow, c._canvas.getSaveCount(), rgb_of(c).copy())
    colour = c._fill_paint.getColor()
    spy = c._fill_paint = PaintSpy(c._fill_paint)
    saves.clear()
    for xy in ((bad, 0), (0, bad)):
        with pytest.raises(TypeError):
            getattr(c, call)(*xy, rows565(noise(2, 2, 1)))
    assert spy.calls == [] and saves == []                           # nothing read, nothing set, nothing saved
    c._fill_paint = spy.real
    assert c._fill_paint.getColor() == colour
    assert (c._gradient_paint, c._pattern_paint, c._shadow, c._canvas.getSaveCount()) == before[:4]
    assert np.array_equal(rgb_of(c), before[4])


# ---- the cost, and the same pixels as C++ ------------------------------------------------------------------------

def test_a_flat_picture_is_one_fill_a_row():
    class Counting(SkiaCanvas):
        fills = 0

        def fill_rect(self, *a):
            Counting.fills += 1
            super().fill_rect(*a)

    c = make_canvas(64, 16, Counting)
    Counting.fills = 0
    c.blit_rows(0, 0, PixelRows(64, 16, PIXEL_RGB565BE, bytes([0xAB]) * (64 * 16 * 2)))
    assert Counting.fills == 16


def golden_picture(gw=40, gh=30) -> bytes:
    """the formula of golden_picture() in cyd/src/canvas_rows_selftest.cpp"""
    out = bytearray()
    for row in range(gh):
        for col in range(gw):
            px = (col * 1237 + row * 7919 + col * row * 31) & 0xFFFF
            if (col // 5 + row // 4) % 3 == 0:
                px = (row * 2111) & 0xFFFF
            out += bytes([px >> 8, px & 0xFF])
    return bytes(out)


def test_the_golden_picture_has_the_pixels_the_cpp_canvases_produce():
    c = make_canvas(40, 30)
    assert c.blit_rows(0, 0, PixelRows(40, 30, PIXEL_RGB565BE, golden_picture())) is True
    h = 14695981039346656037
    for byte in rgb_of(c).tobytes():
        h = ((h ^ byte) * 1099511628211) & (2 ** 64 - 1)
    assert h == GOLDEN_HASH


# ---- the generic default and the paint: the stated limit of a backend whose save() does not cover it ------------------

def _paint_after_the_default(canvas_class):
    """Set a fill colour and a shadow, call the GENERIC default (not a backend's own override), then draw a
    square with whatever paint is left: (the square's colour, the colour at the shadow's place)."""
    c = make_canvas(canvas_class=canvas_class)
    c.set_fill_color(9, 80, 200, 255)
    c.set_shadow(6, 6, 0, (255, 0, 0, 255))
    px = np.zeros((6, 8, 3), dtype=np.uint8)
    px[:] = (200, 0, 100)                                       # one colour: what a run leaves as the fill colour
    assert Canvas.blit_rows_default(c, 2, 2, rows565(px)) is True
    c.fill_rect(30, 20, 10, 10)
    shot = rgb_of(c)
    return tuple(int(v) for v in shot[25, 35]), tuple(int(v) for v in shot[28, 44])


def test_the_default_on_a_canvas_whose_save_covers_the_paint_gives_it_back():
    square, shadow = _paint_after_the_default(PaintSaving)
    assert square == (9, 80, 200)                  # the caller's fill colour, not the picture's
    assert shadow == (255, 0, 0)                   # and the caller's shadow


def test_the_default_on_a_canvas_whose_save_does_not_cover_the_paint_leaves_the_pictures_paint():
    """The stated limit of the default: with a backend whose save()/restore() keep only transform and clip, the fill
    colour is the picture's last colour and the shadow is cleared.  (The Skia canvas's own blit_rows keeps the
    paint; only the generic default shows this.)"""
    square, shadow = _paint_after_the_default(SkiaCanvas)
    assert square == tuple(int(v) for v in expand(np.array([[[200, 0, 100]]], dtype=np.uint8))[0, 0])
    assert square != (9, 80, 200)
    assert shadow == (0, 0, 0)
