"""
ComposeUX Render Engine - Skia Desktop Backend (Layer 1)

Implements the Canvas drawing contract using skia-python.
Phase 1: raster (bitmap-backed) surface that saves to PNG.
GPU surface and live windowing can be added in later phases.

Text ([CXC-R-DRAW-FONT], M2): three modes, in precedence order —
  1. bitmap atlas (opt-in via enable_bitmap_atlas) — CYD-parity checks;
  2. FreeType engine raster (DEFAULT) — the engine rasterizes bundled
     IBM Plex glyphs itself (ft_text.py) and Skia only blits them, which
     is what makes text byte-identical across macOS and Linux/aarch64
     (skia's own text path delegates to CoreText/FreeType per-OS and
     their AA coverage differs);
  3. native Skia text — fallback when the bundled fonts are unreachable,
     or forced with COMPOSEIO_NATIVE_TEXT=1 (output is then no longer
     cross-platform-stable).
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

import numpy as np
import skia

from .canvas import (
    _blit_position,
    pattern_matrix,
    pattern_size_ok,
    ArcTo,
    Canvas,
    Close,
    CurveTo,
    GradientStop,
    LineTo,
    MoveTo,
    PathCommand,
    PixelRows,
    QuadTo,
    Size,
    TextMetrics,
    FILL_EVENODD,
    FILL_NONZERO,
    clamp_layer_alpha,
    normalize_fill_rule,
    warn_once,
)

if TYPE_CHECKING:
    from .bitmap_font import BitmapFontAtlas


def _color(r: int, g: int, b: int, a: int = 255) -> int:
    """Convert RGBA 0-255 to a Skia Color value."""
    return skia.ColorSetARGB(a, r, g, b)


def _build_skia_path(commands: List[PathCommand],
                     rule: str = FILL_NONZERO) -> skia.Path:
    """Translate our PathCommand list into a Skia Path object, filled under
    *rule* ([CXC-R-DRAW-FILL-RULE]: nonzero = kWinding, evenodd =
    kEvenOdd)."""
    path = skia.Path()
    if rule == FILL_EVENODD:
        path.setFillType(skia.PathFillType.kEvenOdd)
    for cmd in commands:
        match cmd:
            case MoveTo(x, y):
                path.moveTo(x, y)
            case LineTo(x, y):
                path.lineTo(x, y)
            case CurveTo(cp1x, cp1y, cp2x, cp2y, x, y):
                path.cubicTo(cp1x, cp1y, cp2x, cp2y, x, y)
            case QuadTo(x1, y1, x, y):
                path.quadTo(x1, y1, x, y)
            case ArcTo(rx, ry, rotation, large_arc, sweep, x, y):
                arc_size = skia.Path.ArcSize.kLarge_ArcSize if large_arc else skia.Path.ArcSize.kSmall_ArcSize
                sweep_dir = skia.PathDirection.kCW if sweep else skia.PathDirection.kCCW
                path.arcTo(rx, ry, rotation, arc_size, sweep_dir, x, y)
            case Close():
                path.close()
    return path


# Process-wide typeface cache: (family, weight) -> skia.Typeface
_TYPEFACE_CACHE: dict = {}

# Process-wide colorized FreeType glyph images:
# (face_file, size26.6, char, r, g, b, a) -> skia.Image
_FT_IMAGE_CACHE: dict = {}

# Weight string -> Skia font weight constant
_WEIGHT_MAP = {
    "regular": skia.FontStyle.kNormal_Weight,
    "medium": skia.FontStyle.kMedium_Weight,
    "bold": skia.FontStyle.kBold_Weight,
}


def _make_typeface(family: str, weight: str) -> skia.Typeface:
    """Resolve a typeface for (family, weight).

    Per [CXC-R-DRAW-FONT] (2026-07-06): ComposeUX bundles IBM Plex Sans +
    IBM Plex Mono and loads them via Typeface.MakeFromFile so every
    platform rasterizes the SAME glyph outlines — this is what makes text
    pixel-identical across macOS and Linux/aarch64 (fontconfig/CoreText
    never picks a face).  System-font lookup remains only as a last-ditch
    fallback when the bundled files are unreachable (no repo, no bus).
    """
    from .fonts import resolve_font_path
    path = resolve_font_path(family, weight)
    if path is not None:
        tf = skia.Typeface.MakeFromFile(path)
        if tf is not None:
            return tf
    # Fallback: system font stack (output no longer cross-platform-stable)
    w = _WEIGHT_MAP.get(weight, skia.FontStyle.kNormal_Weight)
    style = skia.FontStyle(w, skia.FontStyle.kNormal_Width,
                           skia.FontStyle.kUpright_Slant)
    tf = skia.Typeface.MakeFromName(family, style)
    return tf if tf is not None else skia.Typeface.MakeDefault()



def _f32(v: float) -> float:
    """Round a Python float to the nearest float32 (Skia's SkScalar)."""
    return struct.unpack("f", struct.pack("f", v))[0]


#: Skia's own cap on a rasterised pattern tile (SkPictureShader: ~4M px)
_PATTERN_MAX_TILE_AREA = 2048.0 * 2048.0


class _TileCache:
    """Rasterised pattern tiles kept across frames, keyed by WHAT the tile
    draws, not by the handle that recorded it.

    ``render_svg`` (like any caller that records a pattern per fill) makes
    a new handle for every fill of every frame, so a cache on the handle
    never hits: at 1c008d2 every pattern fill rasterised its tile twice per
    frame.  The key is a digest of the recorded picture's serialisation
    plus the tile's user size and its pixel size: equal keys draw the same
    operations at the same size, so a hit is the same pixels a fresh
    raster would give.  Least-recently-used entries are dropped past
    ``max_bytes`` of tile pixels."""
    __slots__ = ("max_bytes", "_tiles", "_bytes")

    def __init__(self, max_bytes: int = 32 << 20) -> None:
        self.max_bytes = max_bytes
        self._tiles: "OrderedDict[tuple, skia.Image]" = OrderedDict()
        self._bytes = 0

    def get(self, key: tuple) -> Optional["skia.Image"]:
        img = self._tiles.get(key)
        if img is not None:
            self._tiles.move_to_end(key)
        return img

    def put(self, key: tuple, img: "skia.Image") -> None:
        self._tiles[key] = img
        self._bytes += img.width() * img.height() * 4
        while self._bytes > self.max_bytes and len(self._tiles) > 1:
            _, old = self._tiles.popitem(last=False)
            self._bytes -= old.width() * old.height() * 4

    def __len__(self) -> int:
        return len(self._tiles)


class SkiaPattern:
    """A recorded pattern tile on the Skia backend (end_pattern's handle).

    The tile is rasterised BY THE ENGINE into an 8-bit N32 premultiplied
    image (``tile_image``) and filled through an image shader.  Skia's
    picture shader made that choice itself, by build: the linux aarch64
    wheel rasterised its cached tile at float precision, the macOS wheel at
    8-bit, so translucent anti-aliased tile pixels differed by one level
    (Raspberry Pi 5 finding, 2026-12-02).  The tile is rasterised at the
    device scale of the fill that uses it (same sizing rule as
    SkPictureShader, so tiles stay sharp and cell edges stay exact), on
    first use, and kept in the canvas's ``_TileCache`` under the picture's
    content digest, so the same tile recorded again on a later frame is
    not rasterised again."""
    __slots__ = ("picture", "w", "h", "_cache", "_digest")

    def __init__(self, picture: "skia.Picture", w: float, h: float,
                 cache: Optional[_TileCache] = None) -> None:
        self.picture = picture
        self.w = w
        self.h = h
        self._cache = _TileCache() if cache is None else cache
        self._digest: Optional[bytes] = None

    def tile_size(self, sx: float, sy: float) -> Tuple[int, int]:
        """Tile pixel size for device scale (sx, sy): SkPictureShader's
        rule (scale x tile size, area capped at 2048^2, ceil), in float32."""
        fw = _f32(_f32(sx) * _f32(self.w))
        fh = _f32(_f32(sy) * _f32(self.h))
        area = _f32(fw * fh)
        if area > _PATTERN_MAX_TILE_AREA:
            k = _f32(math.sqrt(_f32(_PATTERN_MAX_TILE_AREA / area)))
            fw, fh = _f32(fw * k), _f32(fh * k)
        return max(1, math.ceil(fw)), max(1, math.ceil(fh))

    def _key(self, tw: int, th: int) -> tuple:
        if self._digest is None:
            self._digest = hashlib.blake2b(
                self.picture.serialize().bytes(), digest_size=16).digest()
        return (self._digest, self.w, self.h, tw, th)

    def tile_image(self, tw: int, th: int) -> "skia.Image":
        """The tile rasterised into a tw x th 8-bit N32 premultiplied image
        (no colour space: the destination surface has none either)."""
        key = self._key(tw, th)
        img = self._cache.get(key)
        if img is None:
            surf = skia.Surface.MakeRaster(
                skia.ImageInfo.MakeN32Premul(tw, th))
            cv = surf.getCanvas()
            cv.clear(skia.ColorTRANSPARENT)
            cv.scale(_f32(tw / _f32(self.w)), _f32(th / _f32(self.h)))
            cv.drawPicture(self.picture)
            img = surf.makeImageSnapshot()
            self._cache.put(key, img)
        return img


class _PatternFill:
    """The pattern paint as style state: the handle plus its pattern-to-
    user matrix.  The image shader is built at fill time, because the tile's
    raster resolution depends on the transform in force AT THE FILL."""
    __slots__ = ("pattern", "local")

    def __init__(self, pattern: SkiaPattern, local: "skia.Matrix") -> None:
        self.pattern = pattern
        self.local = local

    def paint_for(self, ctm: "skia.Matrix") -> skia.Paint:
        pat = self.pattern
        total = skia.Matrix.Concat(ctm, self.local)
        size = skia.Size(1.0, 1.0)
        if not total.decomposeScale(size, skia.Matrix()):
            det = abs(total.getScaleX() * total.getScaleY()
                      - total.getSkewX() * total.getSkewY())
            r = math.sqrt(det) if det > 0.0 and math.isfinite(det) else 1.0
            size = skia.Size(r, r)
        tw, th = pat.tile_size(size.width(), size.height())
        img = pat.tile_image(tw, th)
        lm = skia.Matrix.Concat(self.local, skia.Matrix.Scale(
            _f32(1.0 / _f32(tw / _f32(pat.w))),
            _f32(1.0 / _f32(th / _f32(pat.h)))))
        # The shader goes in through the constructor, which takes a
        # reference.  skia-python's Paint.setShader serialises the shader
        # and deserialises a copy: for an image shader that copies the whole
        # tile on every fill (3.7 ms for a 905 x 205 tile on an M4 Pro) --
        # the 1c008d2 pattern-frame regression.
        # Same pixels either way (tests/render/test_pattern_tile_cache.py).
        return skia.Paint(
            AntiAlias=True, Style=skia.Paint.kFill_Style,
            Shader=img.makeShader(
                skia.TileMode.kRepeat, skia.TileMode.kRepeat,
                skia.SamplingOptions(skia.FilterMode.kLinear), lm))


class SkiaCanvas(Canvas):
    """Skia raster backend.

    Creates a bitmap-backed surface.  Call ``save_png(path)`` after
    drawing to persist the result.  ``present()`` is a no-op for the
    raster backend (it exists for API symmetry so widgets don't need
    to know what backend they're running on).
    """

    def __init__(self) -> None:
        self._surface: Optional[skia.Surface] = None
        self._canvas: Optional[skia.Canvas] = None
        # One entry per open save()/save_layer(): True for a layer.  Lets
        # restore() detect an unbalanced pop and present() close a layer
        # left open ([CXC-R-DRAW-SAVE-LAYER] boundary).
        self._save_kinds: List[bool] = []
        self._width = 0
        self._height = 0

        # Current style state
        self._fill_paint = skia.Paint()
        self._fill_paint.setAntiAlias(True)
        self._fill_paint.setStyle(skia.Paint.kFill_Style)

        self._stroke_paint = skia.Paint()
        self._stroke_paint.setAntiAlias(True)
        self._stroke_paint.setStyle(skia.Paint.kStroke_Style)
        self._stroke_paint.setStrokeWidth(1.0)

        self._opacity: float = 1.0

        # Shadow state (None when disabled)
        self._shadow: Optional[Tuple[float, float, float, Tuple[int, int, int, int]]] = None

        # Font state — default face is the bundled Plex Sans ([CXC-R-DRAW-FONT])
        typeface = _TYPEFACE_CACHE.get(("sans-serif", "regular"))
        if typeface is None:
            typeface = _make_typeface("sans-serif", "regular")
            _TYPEFACE_CACHE[("sans-serif", "regular")] = typeface
        self._typeface: skia.Typeface = typeface
        self._font: skia.Font = skia.Font(self._typeface, 14)
        self._font.setEdging(skia.Font.Edging.kSubpixelAntiAlias)

        # Gradient paint (replaces fill paint when set)
        self._gradient_paint: Optional[skia.Paint] = None

        # Pattern paint ([CXC-R-DRAW-PATTERN-SHADER]): style state popped by
        # restore() (one entry per open save in _pattern_stack); wins over
        # the gradient and the colour until a set_fill_color / gradient.
        self._pattern_paint: Any = None   # skia.Paint | _PatternFill | None
        self._pattern_stack: List[Any] = []
        # the open begin_pattern recording, if any (see begin_pattern)
        self._pattern_rec: Optional[dict] = None
        # rasterised pattern tiles, across frames (see _TileCache)
        self._tile_cache = _TileCache()

        # Bitmap font atlas (opt-in via enable_bitmap_atlas)
        self._bitmap_atlas: Optional[BitmapFontAtlas] = None
        self._font_size: float = 14.0  # tracked for atlas mode
        self._bitmap_font_bold: bool = False  # tracked for atlas bold selection

        # FreeType engine-raster text (the M2 default; see module docstring)
        self._font_family: str = "sans-serif"
        self._font_weight: str = "regular"
        self._ft_text: bool = os.environ.get("COMPOSEIO_NATIVE_TEXT") != "1"

        # [CXC-ICP-S2-FONTSCALE] the console font-scale MULTIPLIER, applied at
        # the ONE set_font chokepoint so it threads through every text DRAW and
        # every measure_text uniformly (all three text paths read _font_size /
        # _font, which set_font scales here).  Default 1.0 -> exact byte parity
        # (size * 1.0 == size), so every non-console scene + every existing
        # golden is untouched.
        self._font_scale: float = 1.0

    # -- helpers ------------------------------------------------------------

    def _active_fill(self) -> skia.Paint:
        """Return the fill paint, applying opacity and gradient overrides.

        For gradient paints, opacity is applied via the paint alpha which
        Skia composites with the shader's stop alphas.  This avoids having
        to rebuild the gradient shader when opacity changes.
        """
        paint = self._pattern_paint or self._gradient_paint or self._fill_paint
        if isinstance(paint, _PatternFill):
            paint = paint.paint_for(self._canvas.getTotalMatrix())
        if self._opacity < 1.0:
            paint = skia.Paint(paint)
            # For both solid and gradient paints, setting the paint alpha
            # causes Skia to composite it with the shader output, effectively
            # scaling all stop alphas by the global opacity.
            paint.setAlpha(int(255 * self._opacity))
        return paint

    def _active_stroke(self) -> skia.Paint:
        paint = self._stroke_paint
        if self._opacity < 1.0:
            paint = skia.Paint(paint)
            paint.setAlpha(int(paint.getAlpha() * self._opacity))
        return paint

    def _apply_shadow(self, paint: skia.Paint) -> skia.Paint:
        """If a shadow is configured, return a new paint with a DropShadow ImageFilter.

        Applies global opacity to the shadow color alpha so that
        set_opacity() affects shadows the same way it affects fills/strokes.
        """
        if self._shadow is None:
            return paint
        ox, oy, blur, (sr, sg, sb, sa) = self._shadow
        # Apply global opacity to shadow alpha
        if self._opacity < 1.0:
            sa = int(sa * self._opacity)
        shadow_filter = skia.ImageFilters.DropShadow(
            ox, oy, blur, blur, _color(sr, sg, sb, sa)
        )
        paint = skia.Paint(paint)
        paint.setImageFilter(shadow_filter)
        return paint

    # -- Surface ------------------------------------------------------------

    def create_surface(self, width: int, height: int) -> None:
        self._width = width
        self._height = height
        info = skia.ImageInfo.MakeN32Premul(width, height)
        self._surface = skia.Surface.MakeRaster(info)
        self._canvas = self._surface.getCanvas()
        self._save_kinds = []
        self._pattern_stack = []
        self._pattern_paint = None
        self._pattern_rec = None

    def _close_open_layers(self) -> None:
        """Close any save_layer left open at present() (one-time warning,
        [CXC-R-DRAW-SAVE-LAYER]): restore down to just below the OUTERMOST
        open layer so its content is composited before the flush."""
        if True not in self._save_kinds or self._canvas is None:
            return
        first = self._save_kinds.index(True)
        warn_once("layer-open-at-present",
                  "save_layer left open at present(); closed by the backend")
        self._canvas.restoreToCount(first + 1)
        del self._save_kinds[first:]

    def present(self) -> None:
        # Raster backend: nothing to flush.  Use save_png() to persist.
        self._close_open_pattern()
        self._close_open_layers()

    def get_surface_size(self) -> Size:
        return Size(float(self._width), float(self._height))

    def save_png(self, path: str) -> None:
        """Write the current surface contents to a PNG file."""
        assert self._surface is not None, "create_surface() not called"
        image = self._surface.makeImageSnapshot()
        image.save(path, skia.kPNG)

    # -- Geometry -----------------------------------------------------------

    def fill_rect(self, x: float, y: float, w: float, h: float) -> None:
        paint = self._apply_shadow(self._active_fill())
        self._canvas.drawRect(skia.Rect.MakeXYWH(x, y, w, h), paint)

    def stroke_rect(self, x: float, y: float, w: float, h: float) -> None:
        paint = self._apply_shadow(self._active_stroke())
        self._canvas.drawRect(skia.Rect.MakeXYWH(x, y, w, h), paint)

    def fill_round_rect(self, x: float, y: float, w: float, h: float,
                        radius: float) -> None:
        paint = self._apply_shadow(self._active_fill())
        rrect = skia.RRect.MakeRectXY(skia.Rect.MakeXYWH(x, y, w, h), radius, radius)
        self._canvas.drawRRect(rrect, paint)

    def stroke_round_rect(self, x: float, y: float, w: float, h: float,
                          radius: float) -> None:
        paint = self._apply_shadow(self._active_stroke())
        rrect = skia.RRect.MakeRectXY(skia.Rect.MakeXYWH(x, y, w, h), radius, radius)
        self._canvas.drawRRect(rrect, paint)

    def fill_circle(self, cx: float, cy: float, r: float) -> None:
        paint = self._apply_shadow(self._active_fill())
        self._canvas.drawCircle(cx, cy, r, paint)

    def stroke_circle(self, cx: float, cy: float, r: float) -> None:
        paint = self._apply_shadow(self._active_stroke())
        self._canvas.drawCircle(cx, cy, r, paint)

    def fill_arc(self, cx: float, cy: float, r: float,
                 start_angle: float, end_angle: float) -> None:
        paint = self._apply_shadow(self._active_fill())
        # Skia uses degrees and a bounding oval rect
        start_deg = math.degrees(start_angle)
        sweep_deg = math.degrees(end_angle - start_angle)
        rect = skia.Rect.MakeXYWH(cx - r, cy - r, 2 * r, 2 * r)
        self._canvas.drawArc(rect, start_deg, sweep_deg, True, paint)

    def stroke_arc(self, cx: float, cy: float, r: float,
                   start_angle: float, end_angle: float) -> None:
        paint = self._apply_shadow(self._active_stroke())
        start_deg = math.degrees(start_angle)
        sweep_deg = math.degrees(end_angle - start_angle)
        rect = skia.Rect.MakeXYWH(cx - r, cy - r, 2 * r, 2 * r)
        self._canvas.drawArc(rect, start_deg, sweep_deg, False, paint)

    def draw_line(self, x1: float, y1: float,
                  x2: float, y2: float) -> None:
        paint = self._apply_shadow(self._active_stroke())
        self._canvas.drawLine(x1, y1, x2, y2, paint)

    def draw_path(self, commands: List[PathCommand]) -> None:
        paint = self._apply_shadow(self._active_stroke())
        self._canvas.drawPath(_build_skia_path(commands), paint)

    def fill_path(self, commands: List[PathCommand],
                  rule: str = FILL_NONZERO) -> None:
        """[CXC-R-DRAW-FILL-RULE] implemented: the rule maps to the Skia
        path fill type, so a gradient fill set before the call is filled
        under the same rule."""
        if rule != FILL_NONZERO:
            rule = normalize_fill_rule(rule)
        paint = self._apply_shadow(self._active_fill())
        self._canvas.drawPath(_build_skia_path(commands, rule), paint)

    # -- Style State --------------------------------------------------------

    def set_fill_color(self, r: int, g: int, b: int, a: int = 255) -> None:
        self._fill_paint.setColor(_color(r, g, b, a))
        # Clear gradient / pattern override when an explicit fill color is set
        self._gradient_paint = None
        self._pattern_paint = None

    def set_stroke_color(self, r: int, g: int, b: int, a: int = 255) -> None:
        self._stroke_paint.setColor(_color(r, g, b, a))

    def set_stroke_width(self, w: float) -> None:
        self._stroke_paint.setStrokeWidth(w)

    def set_linear_gradient(self, x1: float, y1: float,
                            x2: float, y2: float,
                            stops: List[GradientStop]) -> None:
        colors = [_color(s.r, s.g, s.b, s.a) for s in stops]
        positions = [s.offset for s in stops]
        shader = skia.GradientShader.MakeLinear(
            points=[skia.Point(x1, y1), skia.Point(x2, y2)],
            colors=colors,
            positions=positions,
        )
        paint = skia.Paint()
        paint.setAntiAlias(True)
        paint.setStyle(skia.Paint.kFill_Style)
        paint.setShader(shader)
        self._gradient_paint = paint
        self._pattern_paint = None

    def set_radial_gradient(self, cx: float, cy: float, r: float,
                            stops: List[GradientStop]) -> None:
        colors = [_color(s.r, s.g, s.b, s.a) for s in stops]
        positions = [s.offset for s in stops]
        shader = skia.GradientShader.MakeRadial(
            center=skia.Point(cx, cy),
            radius=r,
            colors=colors,
            positions=positions,
        )
        paint = skia.Paint()
        paint.setAntiAlias(True)
        paint.setStyle(skia.Paint.kFill_Style)
        paint.setShader(shader)
        self._gradient_paint = paint
        self._pattern_paint = None

    def set_shadow(self, offset_x: float, offset_y: float,
                   blur: float,
                   color: Tuple[int, int, int, int]) -> None:
        """Configure drop shadow for subsequent draws.

        To clear a shadow, call ``clear_shadow()`` or pass all-zero
        parameters: ``set_shadow(0, 0, 0, (0, 0, 0, 0))``.
        A shadow with color alpha == 0 is treated as "no shadow".
        """
        # Clear when: all params zero, OR color alpha is 0
        r, g, b, a = color
        if (blur <= 0 and offset_x == 0 and offset_y == 0) or a == 0:
            self._shadow = None
        else:
            self._shadow = (offset_x, offset_y, max(blur, 0.0), color)

    def clear_shadow(self) -> None:
        """Remove any active drop shadow."""
        self._shadow = None

    def blit_rows(self, x: int, y: int, rows: PixelRows) -> bool:
        """The generic default, and the caller's paint put back after it.

        This canvas's save()/restore() cover the transform and clip but not
        the fill colour, the shadow or the gradient, and the default sets
        its own colour and clears the shadow.  So the three are kept here and
        put back afterwards, also when a draw call fails half way.  What
        save()/restore() cover for widgets is not changed.

        The position is checked first: a wrong-typed x or y raises TypeError
        before the paint is read or anything is touched."""
        _blit_position(x, y)
        colour = self._fill_paint.getColor()
        gradient, pattern, shadow = self._gradient_paint, self._pattern_paint, self._shadow
        try:
            return self.blit_rows_default(x, y, rows)
        finally:
            self._fill_paint.setColor(colour)
            self._gradient_paint, self._pattern_paint, self._shadow = gradient, pattern, shadow

    def set_opacity(self, a: float) -> None:
        self._opacity = max(0.0, min(1.0, a))


    # -- Pattern shader ([CXC-R-DRAW-PATTERN-SHADER]) -------------------------
    #
    # IMPLEMENTED with ONE repeating image shader per fill: the tile is
    # recorded into an SkPicture, rasterised by the engine into an 8-bit N32
    # premultiplied image (SkiaPattern.tile_image) at the fill's device
    # scale, and a fill under the pattern is ONE draw whose shader tiles the
    # plane, so adjacent cells never clip separately and no hairline appears
    # on a shared cell edge.  Skia's picture shader is NOT used: it chose the
    # tile's precision per build (float on linux aarch64, 8-bit on macOS),
    # which broke the exact pattern goldens on the Raspberry Pi 5.

    _STYLE_FIELDS = ("_fill_paint", "_stroke_paint", "_opacity", "_shadow",
                     "_gradient_paint", "_pattern_paint", "_pattern_stack",
                     "_save_kinds", "_canvas")

    def begin_pattern(self, w: float, h: float) -> None:
        if self._pattern_rec is not None:
            warn_once("pattern-nested",
                      "nested begin_pattern ignored (and its end_pattern)")
            self._pattern_rec["depth"] += 1
            return
        ok = pattern_size_ok(w, h)
        if not ok:
            warn_once("pattern-size",
                      f"begin_pattern({w!r}, {h!r}): size <= 0 or "
                      "non-numeric; records nothing, fills paint nothing")
        fw, fh = (float(w), float(h)) if ok else (1.0, 1.0)
        recorder = skia.PictureRecorder()
        rec_canvas = recorder.beginRecording(skia.Rect.MakeWH(fw, fh))
        rec_canvas.clipRect(skia.Rect.MakeWH(fw, fh))
        # the tile's calls must neither draw on the surface nor leak style
        # state out of the recording: park the outer state, start clean
        saved = {k: getattr(self, k) for k in self._STYLE_FIELDS}
        self._fill_paint = skia.Paint(self._fill_paint)
        self._stroke_paint = skia.Paint(self._stroke_paint)
        self._opacity = 1.0
        self._shadow = None
        self._gradient_paint = None
        self._pattern_paint = None
        self._pattern_stack = []
        self._save_kinds = []
        self._canvas = rec_canvas
        self._pattern_rec = {"recorder": recorder, "saved": saved,
                             "ok": ok, "w": fw, "h": fh, "depth": 0}

    def _finish_pattern(self) -> Optional["SkiaPattern"]:
        rec = self._pattern_rec
        self._pattern_rec = None
        picture = rec["recorder"].finishRecordingAsPicture()
        for k, v in rec["saved"].items():
            setattr(self, k, v)
        if not rec["ok"]:
            return None
        # no raster here: the first fill rasterises the tile at its own
        # device scale (or finds it in the cache from an earlier frame)
        return SkiaPattern(picture, rec["w"], rec["h"], self._tile_cache)

    def end_pattern(self) -> Optional["SkiaPattern"]:
        if self._pattern_rec is None:
            warn_once("pattern-end-without-begin",
                      "end_pattern without begin_pattern: null handle")
            return None
        if self._pattern_rec["depth"] > 0:
            self._pattern_rec["depth"] -= 1
            return None
        return self._finish_pattern()

    def _close_open_pattern(self) -> None:
        if self._pattern_rec is None:
            return
        warn_once("pattern-open-at-present",
                  "pattern recording left open at present(); closed by the "
                  "backend")
        self._pattern_rec["depth"] = 0
        self._finish_pattern()

    def set_pattern_shader(self, pattern: Any, x: float, y: float,
                           matrix: Any) -> None:
        m = pattern_matrix(matrix)
        if m is None:
            warn_once("pattern-matrix",
                      "set_pattern_shader matrix is not invertible or not "
                      "numeric: fills paint nothing")
        if m is None or not isinstance(pattern, SkiaPattern):
            paint = skia.Paint()
            paint.setAntiAlias(True)
            paint.setStyle(skia.Paint.kFill_Style)
            paint.setColor(skia.ColorTRANSPARENT)       # paints nothing
            self._pattern_paint = paint
            return
        a, b, c, d, e, f = m
        local = skia.Matrix.MakeAll(a, c, e, b, d, f, 0.0, 0.0, 1.0)
        local.preTranslate(float(x), float(y))
        self._pattern_paint = _PatternFill(pattern, local)

    # -- Transform & Clip ---------------------------------------------------

    def save(self) -> None:
        self._canvas.save()
        self._save_kinds.append(False)
        self._pattern_stack.append(self._pattern_paint)

    def save_layer(self, alpha: float) -> None:
        """[CXC-R-DRAW-SAVE-LAYER] implemented: an offscreen layer bounded
        by the current clip (Skia saveLayerAlpha), composited once at
        *alpha* by the matching restore().  alpha 1.0 is a plain save()."""
        a = clamp_layer_alpha(alpha)
        if a >= 1.0:
            self._canvas.save()
        else:
            self._canvas.saveLayerAlpha(None, int(round(a * 255.0)))
        self._save_kinds.append(a < 1.0)
        self._pattern_stack.append(self._pattern_paint)

    def restore(self) -> None:
        if self._canvas.getSaveCount() <= 1:
            warn_once("restore-without-save",
                      "restore() with no open save/save_layer ignored")
            return
        self._canvas.restore()
        if self._save_kinds:
            self._save_kinds.pop()
        if self._pattern_stack:
            self._pattern_paint = self._pattern_stack.pop()

    def translate(self, dx: float, dy: float) -> None:
        self._canvas.translate(dx, dy)

    def rotate(self, angle: float) -> None:
        self._canvas.rotate(math.degrees(angle))

    def scale(self, sx: float, sy: float) -> None:
        self._canvas.scale(sx, sy)

    def clip_rect(self, x: float, y: float, w: float, h: float) -> None:
        self._canvas.clipRect(skia.Rect.MakeXYWH(x, y, w, h))

    def clip_round_rect(self, x: float, y: float, w: float, h: float,
                        radius: float) -> None:
        rrect = skia.RRect.MakeRectXY(skia.Rect.MakeXYWH(x, y, w, h), radius, radius)
        self._canvas.clipRRect(rrect)

    def clip_path(self, commands: List[PathCommand],
                  rule: str = FILL_NONZERO) -> None:
        """[CXC-R-DRAW-CLIP-PATH] implemented: an anti-aliased path clip in
        the current transform.  An empty command list is an EMPTY clip."""
        if rule != FILL_NONZERO:
            rule = normalize_fill_rule(rule)
        if not commands:
            self._canvas.clipRect(skia.Rect.MakeEmpty())
            return
        self._canvas.clipPath(_build_skia_path(commands, rule),
                              skia.ClipOp.kIntersect, True)

    # -- Bitmap Font Atlas (opt-in) -----------------------------------------

    def enable_bitmap_atlas(self, atlas_path: str) -> None:
        """Switch text rendering to bitmap font atlas mode.

        When enabled, draw_text() and measure_text() use the atlas
        instead of Skia native text. set_font() still records size
        and weight but does not create a Skia Typeface.

        Spec: [FONT-UNIFY-RENDERER-INTEGRATE]
        """
        from .bitmap_font import BitmapFontAtlas
        self._bitmap_atlas = BitmapFontAtlas(atlas_path)

    def disable_bitmap_atlas(self) -> None:
        """Revert to native Skia text rendering."""
        self._bitmap_atlas = None

    # -- Text ---------------------------------------------------------------

    def set_font_scale(self, scale: float) -> None:
        """Set the console font-scale multiplier ([CXC-ICP-S2-FONTSCALE]).
        Applied to every subsequent set_font size (draw AND measure)."""
        try:
            self._font_scale = float(scale)
        except (TypeError, ValueError):
            self._font_scale = 1.0

    def set_font(self, family: str, size: float,
                 weight: str = "regular") -> None:
        # [CXC-ICP-S2-FONTSCALE] scale here (the single chokepoint) so DRAW and
        # MEASURE stay consistent — no text overflows a box measured at 1.0.
        if self._font_scale != 1.0:
            size = size * self._font_scale
        self._font_size = size
        self._font_family = family
        self._font_weight = weight if weight in ("regular", "medium", "bold") \
            else "regular"
        self._bitmap_font_bold = (weight == "bold")
        if self._bitmap_atlas is not None or self._ft_text:
            # Atlas / FreeType modes: record the state; no Skia typeface
            return
        # Cache typefaces per (family, weight): file load / fontconfig costs
        # ~1-2ms PER CALL, which alone pushed a 20-text-call frame past the
        # 30fps budget on Raspberry Pi.
        cache_key = (family, weight)
        typeface = _TYPEFACE_CACHE.get(cache_key)
        if typeface is None:
            typeface = _make_typeface(family, weight)
            _TYPEFACE_CACHE[cache_key] = typeface
        self._typeface = typeface
        self._font = skia.Font(self._typeface, size)
        self._font.setEdging(skia.Font.Edging.kSubpixelAntiAlias)

    def draw_text(self, text: str, x: float, y: float,
                  align: str = "left") -> None:
        from .fonts import normalize_text
        text = normalize_text(text)
        if self._bitmap_atlas is not None:
            self._draw_text_atlas(text, x, y, align)
            return
        if self._ft_text and self._draw_text_freetype(text, x, y, align):
            return
        # Text always uses the solid fill color, never the gradient paint.
        # This prevents a prior set_linear_gradient() from bleeding into text.
        paint = self._fill_paint
        if self._opacity < 1.0:
            paint = skia.Paint(paint)
            paint.setAlpha(int(paint.getAlpha() * self._opacity))
        paint = self._apply_shadow(paint)
        blob = skia.TextBlob.MakeFromString(text, self._font)
        if blob is None:
            return
        metrics = self.measure_text(text)
        if align == "center":
            x -= metrics.width / 2
        elif align == "right":
            x -= metrics.width
        self._canvas.drawTextBlob(blob, x, y, paint)

    def measure_text(self, text: str) -> TextMetrics:
        from .fonts import normalize_text
        text = normalize_text(text)
        if self._bitmap_atlas is not None:
            return self._bitmap_atlas.measure_text(text, self._font_size, bold=self._bitmap_font_bold)
        if self._ft_text:
            try:
                from .ft_text import get_engine
                m = get_engine().measure(self._font_family, self._font_weight,
                                         self._font_size, text)
                if m is not None:
                    return m
            except Exception:
                pass
        bounds = skia.Rect()
        width = self._font.measureText(text, bounds=bounds)
        fm = self._font.getMetrics()
        return TextMetrics(
            width=width,
            height=fm.fDescent - fm.fAscent,
            ascent=-fm.fAscent,
            descent=fm.fDescent,
        )

    def _draw_text_freetype(self, text: str, x: float, y: float,
                            align: str) -> bool:
        """Engine-rasterized text: FreeType coverage bitmaps colorized with
        the fill color and blitted 1:1 at integer positions.

        Returns False when the bundled faces can't be resolved (caller
        falls back to native Skia text).  Spec: [CXC-R-DRAW-FONT] M2.
        """
        if not text:
            return True
        try:
            from .ft_text import get_engine
        except Exception:
            return False
        eng = get_engine()
        family, weight, size = (self._font_family, self._font_weight,
                                self._font_size)
        # Resolve the face ONCE for the whole run ([CXC-R-DAMAGE] frame budget) —
        # the per-character path re-derived the face file + 26.6 size for every
        # glyph, ~15 500 times a frame on a full terminal grid.
        run = eng.run(family, weight, size)
        if run is None:
            return False

        draw_x = x
        # LEFT-aligned text needs no width, so it needs no measuring pass.  The
        # old code measured unconditionally, which walked every character TWICE
        # (once to sum advances, once to blit) for the ~99% of engine text that
        # is left-aligned.  Centre/right still measure — from the same run.
        if align and align[0] == "c":
            draw_x = x - run.text_width(text) / 2.0
        elif align and align[0] == "r":
            draw_x = x - run.text_width(text)

        fill_color = self._fill_paint.getColor()
        fa = (fill_color >> 24) & 0xFF
        fr = (fill_color >> 16) & 0xFF
        fg = (fill_color >> 8) & 0xFF
        fb = fill_color & 0xFF
        if self._opacity < 1.0:
            fa = int(fa * self._opacity)

        pen = int(round(draw_x))
        base = int(round(y))
        face_key = run.key
        glyph = run.glyph
        fallback_advance = int(size * 0.5)
        for ch in text:
            g = glyph(ch)
            if g is None:
                pen += fallback_advance
                continue
            if g.width > 0 and g.height > 0:
                img_key = (*face_key, ch, fr, fg, fb, fa)
                image = _FT_IMAGE_CACHE.get(img_key)
                if image is None:
                    rgba = np.zeros((g.height, g.width, 4), dtype=np.uint8)
                    rgba[..., 0] = fr
                    rgba[..., 1] = fg
                    rgba[..., 2] = fb
                    # CYD alpha-modulation formula: (cov * fa + 127) // 255
                    rgba[..., 3] = ((g.bitmap.astype(np.uint16) * fa + 127)
                                    // 255).astype(np.uint8)
                    image = skia.Image.fromarray(
                        rgba, colorType=skia.ColorType.kRGBA_8888_ColorType)
                    _FT_IMAGE_CACHE[img_key] = image
                if image is not None:
                    self._canvas.drawImage(image,
                                           float(pen + g.bearing_x),
                                           float(base - g.bearing_y))
            pen += g.advance
        return True

    def _draw_text_atlas(self, text: str, x: float, y: float,
                         align: str) -> None:
        """Render text using the bitmap font atlas.

        Matches CYD ESP32Canvas::draw_text (canvas_esp32.cpp lines 1372-1431):
        same atlas lookup, scale computation, nearest-neighbor glyph blitting,
        and alpha blending with fill color.

        Spec: [FONT-UNIFY-RENDERER-BLIT]
        """
        if not text:
            return

        atlas_obj = self._bitmap_atlas
        font_size = self._font_size
        bold = self._bitmap_font_bold

        target = int(font_size + 0.5)
        atlas = atlas_obj.find_atlas(target, bold=bold)
        if atlas is None:
            return

        scale = font_size / float(atlas.size)
        m = self.measure_text(text)

        draw_x = x
        if align and align[0] == "c":
            draw_x = x - m.width / 2.0
        elif align and align[0] == "r":
            draw_x = x - m.width

        draw_y = y - m.ascent

        # Extract fill color components from the paint
        fill_color = self._fill_paint.getColor()
        fa = (fill_color >> 24) & 0xFF
        fr = (fill_color >> 16) & 0xFF
        fg = (fill_color >> 8) & 0xFF
        fb = fill_color & 0xFF

        if self._opacity < 1.0:
            fa = int(fa * self._opacity)

        for ch in text:
            char_code = ord(ch)
            glyph = atlas_obj.get_glyph(char_code, atlas)
            if glyph is None or not glyph.bitmap:
                draw_x += atlas.size * 0.5 * scale
                continue

            glyph_w = glyph.width
            glyph_h = glyph.height
            gx = draw_x + glyph.bearing_x * scale
            gy = draw_y + (atlas.ascent - glyph.bearing_y) * scale

            # Nearest-neighbor scaling matching CYD integer arithmetic
            sw = int(glyph_w * scale + 0.5)
            sh = int(glyph_h * scale + 0.5)
            igx = int(gx + 0.5)
            igy = int(gy + 0.5)

            if sw <= 0 or sh <= 0:
                draw_x += glyph.advance * scale
                continue

            bitmap_data = glyph.bitmap

            # Build scaled RGBA image with fill color and modulated alpha
            # using the same nearest-neighbor as CYD: src_row = py * glyph_h / sh
            rgba = np.zeros((sh, sw, 4), dtype=np.uint8)
            for py in range(sh):
                src_row = py * glyph_h // sh
                for px in range(sw):
                    src_col = px * glyph_w // sw
                    alpha = bitmap_data[src_row * glyph_w + src_col]
                    if alpha == 0:
                        continue
                    # Modulate glyph alpha with fill alpha (CYD formula)
                    final_a = (alpha * fa + 127) // 255
                    if final_a == 0:
                        continue
                    rgba[py, px] = [fr, fg, fb, final_a]

            # Create Skia image from the RGBA array and draw it
            glyph_image = skia.Image.fromarray(
                rgba, colorType=skia.ColorType.kRGBA_8888_ColorType
            )
            if glyph_image is not None:
                dest = skia.Rect.MakeXYWH(float(igx), float(igy), float(sw), float(sh))
                sampling = skia.SamplingOptions(skia.FilterMode.kNearest)
                self._canvas.drawImageRect(glyph_image, dest, sampling)

            draw_x += glyph.advance * scale

    # -- Image --------------------------------------------------------------

    def draw_image(self, image_handle: Any, x: float, y: float,
                   w: float, h: float) -> None:
        if image_handle is None:
            return
        dest = skia.Rect.MakeXYWH(x, y, w, h)
        self._canvas.drawImageRect(image_handle, dest)

    def decode_image(self, data: bytes) -> Any:
        """Decode raw image bytes (PNG/JPEG) to a backend handle.

        Backend codec helper used by the engine AssetManager for doc://
        payloads (Layer 1 'asset decoding' per [CXC-R-ARCH]).  Returns
        None if the bytes are not a decodable image.
        """
        try:
            import io
            return skia.Image.open(io.BytesIO(data))
        except Exception:
            return None

    def load_image(self, uri: str) -> Any:
        """Load an image from a local path, file://, or bus://assets/… (fetched from bus storage).

        `bus://assets/…` resolves via composeio.resolve against the bus master's storage
        service (DP-CIO-23). `doc://` is a *document* reference, not an image source, and
        still raises. Returns None if the image cannot be opened/fetched.
        """
        if uri.startswith("doc://"):
            raise NotImplementedError(
                f"doc:// is a document reference, not an image source: {uri}"
            )
        if uri.startswith("bus://"):
            try:
                import io
                from composeio.resolve import resolve_bytes
                return skia.Image.open(io.BytesIO(resolve_bytes(uri)))
            except Exception:
                return None
        path = uri.replace("file://", "")
        try:
            return skia.Image.open(path)
        except Exception:
            return None
