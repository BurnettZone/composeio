"""
ComposeUX Render Engine - Platform-Independent Drawing Contract (Layer 1)

Spec: [CXC-R-DRAW-CONTRACT]

Every platform backend (Skia, Canvas 2D, ESP32 framebuffer) implements this
abstract interface. Widget code draws against this contract and never imports
a platform-specific rendering library directly.

All coordinates are in logical pixels. The backend handles DPI scaling.
Angles are in radians. Colors are RGBA 0-255.
"""

import logging
import numbers
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Value types used across the contract
# ---------------------------------------------------------------------------

@dataclass
class Size:
    width: float
    height: float


@dataclass
class TextMetrics:
    width: float
    height: float
    ascent: float
    descent: float


@dataclass
class GradientStop:
    """A color stop in a gradient.  offset is 0.0-1.0."""
    offset: float
    r: int
    g: int
    b: int
    a: int = 255


# Path command types used by draw_path / fill_path
@dataclass
class MoveTo:
    x: float
    y: float


@dataclass
class LineTo:
    x: float
    y: float


@dataclass
class CurveTo:
    """Cubic bezier."""
    cp1x: float
    cp1y: float
    cp2x: float
    cp2y: float
    x: float
    y: float


@dataclass
class QuadTo:
    """Quadratic bezier (SVG Q command)."""
    x1: float
    y1: float
    x: float
    y: float


@dataclass
class ArcTo:
    """Elliptical arc (SVG A command)."""
    rx: float
    ry: float
    rotation: float   # x-axis rotation in degrees
    large_arc: bool
    sweep: bool
    x: float
    y: float


@dataclass
class Close:
    pass


PathCommand = MoveTo | LineTo | CurveTo | QuadTo | ArcTo | Close


# ---------------------------------------------------------------------------
# Fill rules, path bounds and one-time contract warnings
# ([CXC-R-DRAW-FILL-RULE] [CXC-R-DRAW-CLIP-PATH] [CXC-R-DRAW-SAVE-LAYER])
# ---------------------------------------------------------------------------

FILL_NONZERO = "nonzero"
FILL_EVENODD = "evenodd"
FILL_RULES = (FILL_NONZERO, FILL_EVENODD)

_contract_log = logging.getLogger("composeio.render.canvas")
_contract_warned: set = set()


def warn_once(key: str, message: str) -> None:
    """Log *message* once per process for *key* (the contract's
    "warns once per process" rule).  Never raises."""
    if key in _contract_warned:
        return
    _contract_warned.add(key)
    _contract_log.warning("[CXC-R-DRAW] %s", message)


def warn_degraded(primitive: str, message: str) -> None:
    """The one-time warning a degrading backend emits for *primitive*."""
    warn_once(f"degraded:{primitive}", message)


def normalize_fill_rule(rule: Any) -> str:
    """Return ``"nonzero"`` or ``"evenodd"``.  Any other value is a caller
    error: it is treated as ``nonzero`` with a one-time warning."""
    if rule == FILL_NONZERO or rule == FILL_EVENODD:
        return rule
    if isinstance(rule, str) and rule.strip().lower() in FILL_RULES:
        return rule.strip().lower()
    warn_once("invalid-fill-rule",
              f"fill rule {rule!r} is not nonzero/evenodd; using nonzero")
    return FILL_NONZERO


def clamp_layer_alpha(alpha: Any) -> float:
    """``save_layer`` alpha: clamped to 0.0 - 1.0; a non-numeric value is
    treated as 1.0 with a one-time warning."""
    try:
        a = float(alpha)
    except (TypeError, ValueError):
        warn_once("invalid-layer-alpha",
                  f"save_layer alpha {alpha!r} is not numeric; using 1.0")
        return 1.0
    if a != a:                                          # NaN
        warn_once("invalid-layer-alpha",
                  "save_layer alpha is NaN; using 1.0")
        return 1.0
    return 0.0 if a < 0.0 else 1.0 if a > 1.0 else a


def path_bounds(commands: List["PathCommand"]
                ) -> Tuple[float, float, float, float]:
    """Conservative (x0, y0, x1, y1) over every coordinate of *commands*
    (control points included).  An arc contributes its end point and a box
    of its radii around it, so the result always contains the arc.  Empty
    input returns (0, 0, 0, 0)."""
    xs: List[float] = []
    ys: List[float] = []
    for cmd in commands:
        if isinstance(cmd, (MoveTo, LineTo)):
            xs.append(cmd.x); ys.append(cmd.y)
        elif isinstance(cmd, CurveTo):
            xs += [cmd.cp1x, cmd.cp2x, cmd.x]
            ys += [cmd.cp1y, cmd.cp2y, cmd.y]
        elif isinstance(cmd, QuadTo):
            xs += [cmd.x1, cmd.x]
            ys += [cmd.y1, cmd.y]
        elif isinstance(cmd, ArcTo):
            r = max(abs(cmd.rx), abs(cmd.ry))
            xs += [cmd.x - 2 * r, cmd.x + 2 * r]
            ys += [cmd.y - 2 * r, cmd.y + 2 * r]
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))



# ---------------------------------------------------------------------------
# Pattern shader helpers ([CXC-R-DRAW-PATTERN-SHADER])
# ---------------------------------------------------------------------------

#: the degraded path paints nothing above this many cells per fill
MAX_PATTERN_CELLS = 4096


def pattern_size_ok(w: Any, h: Any) -> bool:
    """``begin_pattern`` size check: both numbers, finite and > 0."""
    try:
        fw, fh = float(w), float(h)
    except (TypeError, ValueError):
        return False
    return (fw > 0.0 and fh > 0.0 and fw != float("inf")
            and fh != float("inf"))


def pattern_matrix(matrix: Any) -> Optional[Tuple[float, ...]]:
    """The six-number pattern matrix as floats, or None when a member is
    non-numeric / non-finite or the matrix is not invertible."""
    try:
        m = tuple(float(v) for v in matrix)
    except (TypeError, ValueError):
        return None
    if len(m) != 6 or any(v != v or v in (float("inf"), float("-inf"))
                          for v in m):
        return None
    if m[0] * m[3] - m[1] * m[2] == 0.0:
        return None
    return m


@dataclass
class DegradedPattern:
    """The handle the ABC's degraded ``end_pattern`` returns: the recorded
    tile (contract calls in tile space) and its size."""
    ops: List[Tuple[str, tuple]]
    w: float
    h: float


def _circle_cmds(cx: float, cy: float, r: float) -> List["PathCommand"]:
    k = 0.5522847498307936 * r
    return [MoveTo(cx + r, cy),
            CurveTo(cx + r, cy + k, cx + k, cy + r, cx, cy + r),
            CurveTo(cx - k, cy + r, cx - r, cy + k, cx - r, cy),
            CurveTo(cx - r, cy - k, cx - k, cy - r, cx, cy - r),
            CurveTo(cx + k, cy - r, cx + r, cy - k, cx + r, cy),
            Close()]


def _sector_cmds(cx: float, cy: float, r: float, a0: float, a1: float
                 ) -> List["PathCommand"]:
    import math
    n = max(2, int(abs(a1 - a0) / (math.pi / 32)) + 1)
    out: List[PathCommand] = [MoveTo(cx, cy)]
    for i in range(n + 1):
        a = a0 + (a1 - a0) * i / n
        out.append(LineTo(cx + r * math.cos(a), cy + r * math.sin(a)))
    out.append(Close())
    return out


def _svd_ops(m: Tuple[float, ...]) -> List[Tuple[str, tuple]]:
    """translate / rotate / scale / rotate calls equal to the affine *m*
    (x' = a*x + c*y + e, y' = b*x + d*y + f): the contract has no matrix
    call, and any 2x2 linear part is R(t1) * S(s1, s2) * R(t2)."""
    import math
    a, b, c, d, e, f = m
    # linear part [[a, c], [b, d]]
    E, F = (a + d) / 2.0, (a - d) / 2.0
    G, H = (b - c) / 2.0, (b + c) / 2.0
    q, r = math.hypot(E, G), math.hypot(F, H)
    s1, s2 = q + r, q - r
    a1, a2 = math.atan2(H, F), math.atan2(G, E)
    t1, t2 = (a2 + a1) / 2.0, (a2 - a1) / 2.0
    ops: List[Tuple[str, tuple]] = []
    if e or f:
        ops.append(("translate", (e, f)))
    if t1:
        ops.append(("rotate", (t1,)))
    if s1 != 1.0 or s2 != 1.0:
        ops.append(("scale", (s1, s2)))
    if t2:
        ops.append(("rotate", (t2,)))
    return ops


# ---------------------------------------------------------------------------
# Pixel rows (Canvas.blit_rows)
# ---------------------------------------------------------------------------

# Pixel formats of Canvas.blit_rows: name -> bytes a pixel.  The names are the C++ PixelFormat's.
PIXEL_RGB565BE = "rgb565be"
PIXEL_FORMAT_BYTES = {PIXEL_RGB565BE: 2}

# The largest width or height of a PixelRows (the C++ kMaxPixelRowsSide), and the farthest a picture may be
# put: x and y within -MAX_PIXEL_ROWS_POS .. MAX_PIXEL_ROWS_POS (the C++ kMaxPixelRowsPos).
MAX_PIXEL_ROWS_SIDE = 32767
MAX_PIXEL_ROWS_POS = 32767

ROWS_BAD = "bad"        # draw nothing, answer False
ROWS_EMPTY = "empty"    # draw nothing, answer True
ROWS_OK = "ok"


@dataclass(frozen=True)
class PixelRows:
    """A picture handed to Canvas.blit_rows: rows of pixels, tightly packed
    (row stride = w * bytes of the format, no padding), opaque.

    A small frozen value, read once by the call; the canvas keeps nothing of
    it after blit_rows returns.  `data` stays the caller's: it must hold the
    same bytes until the call returns (a bytearray or a memoryview that
    changes meanwhile is the caller's doing).

      w, h    ints, 0 .. MAX_PIXEL_ROWS_SIDE.  Zero in either: an empty
              picture, valid, draws nothing.
      format  a name of PIXEL_FORMAT_BYTES ("rgb565be").
      data    any bytes-like object (bytes, bytearray, memoryview) holding at
              least w * h * bytes-of-the-format bytes (more is allowed, the
              rest is not read).  May be None only for an empty picture.

    The C++ PixelRows has the same four fields, and a fifth, `size`, since a
    pointer does not know its length.
    """
    w: int
    h: int
    format: str
    data: Any


def _is_size(n: Any) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= MAX_PIXEL_ROWS_SIDE


def _rows_bytes(data: Any) -> Optional[memoryview]:
    try:
        return memoryview(data).cast("B")
    except (TypeError, ValueError):
        return None


def _position_int(v: Any, name: str) -> int:
    if isinstance(v, bool) or not isinstance(v, numbers.Integral):
        raise TypeError(f"blit_rows: {name} must be an int, not {type(v).__name__}")
    return int(v)


def _blit_position(x: Any, y: Any) -> Optional[Tuple[int, int]]:
    """(x, y) as ints when both are within -MAX_PIXEL_ROWS_POS ..
    MAX_PIXEL_ROWS_POS; None when either is outside (bad input).  An x or y
    that is not an int (None, a str, a float, a bool; numpy integers are ints
    here) raises TypeError: the caller's error.  Both are typed first, then
    ranged, before any arithmetic on them."""
    nx, ny = _position_int(x, "x"), _position_int(y, "y")
    if abs(nx) > MAX_PIXEL_ROWS_POS or abs(ny) > MAX_PIXEL_ROWS_POS:
        return None
    return nx, ny


def check_pixel_rows(rows: Any) -> Tuple[str, Optional[memoryview]]:
    """The one validity rule, the same for every canvas (the C++
    check_pixel_rows): (ROWS_BAD | ROWS_EMPTY | ROWS_OK, the data as bytes)."""
    if not isinstance(rows, PixelRows):
        return ROWS_BAD, None
    try:
        bpp = PIXEL_FORMAT_BYTES.get(rows.format)
    except TypeError:
        bpp = None
    if bpp is None or not _is_size(rows.w) or not _is_size(rows.h):
        return ROWS_BAD, None
    if rows.w == 0 or rows.h == 0:
        return ROWS_EMPTY, None
    view = None if rows.data is None else _rows_bytes(rows.data)
    if view is None or len(view) < rows.w * rows.h * bpp:
        return ROWS_BAD, None
    return ROWS_OK, view


def _rgb565be_runs(row: memoryview, w: int):
    """(column, run length, (r, g, b)) of the runs of equal pixels in one row
    of rgb565be: the high byte first, each channel spread to 8 bits."""
    col = 0
    while col < w:
        b0, b1 = row[col * 2], row[col * 2 + 1]
        run = 1
        while col + run < w and row[(col + run) * 2] == b0 and row[(col + run) * 2 + 1] == b1:
            run += 1
        v = (b0 << 8) | b1
        r, g, b = v >> 8 & 0xF8, v >> 3 & 0xFC, v << 3 & 0xF8
        yield col, run, (r | r >> 5, g | g >> 6, b | b >> 5)
        col += run


# ---------------------------------------------------------------------------
# Abstract drawing canvas
# ---------------------------------------------------------------------------

class Canvas(ABC):
    """Platform-independent drawing surface.

    Implements the full Layer 1 drawing primitive contract defined in
    [CXC-R-DRAW-CONTRACT].  A concrete backend (Skia, Canvas 2D, framebuffer)
    subclasses this and translates every call to platform-specific API.
    """

    # -- Geometry -----------------------------------------------------------

    @abstractmethod
    def fill_rect(self, x: float, y: float, w: float, h: float) -> None:
        """Filled rectangle using current fill style."""

    @abstractmethod
    def stroke_rect(self, x: float, y: float, w: float, h: float) -> None:
        """Outlined rectangle using current stroke style."""

    @abstractmethod
    def fill_round_rect(self, x: float, y: float, w: float, h: float,
                        radius: float) -> None:
        """Rounded filled rectangle."""

    @abstractmethod
    def stroke_round_rect(self, x: float, y: float, w: float, h: float,
                          radius: float) -> None:
        """Outlined rounded rectangle using current stroke style."""

    @abstractmethod
    def fill_circle(self, cx: float, cy: float, r: float) -> None:
        """Filled circle."""

    @abstractmethod
    def stroke_circle(self, cx: float, cy: float, r: float) -> None:
        """Circle outline."""

    @abstractmethod
    def fill_arc(self, cx: float, cy: float, r: float,
                 start_angle: float, end_angle: float) -> None:
        """Filled arc sector (pie slice). Angles in radians."""

    @abstractmethod
    def stroke_arc(self, cx: float, cy: float, r: float,
                   start_angle: float, end_angle: float) -> None:
        """Arc outline. Angles in radians."""

    @abstractmethod
    def draw_line(self, x1: float, y1: float,
                  x2: float, y2: float) -> None:
        """Line segment using current stroke style."""

    @abstractmethod
    def draw_path(self, commands: List[PathCommand]) -> None:
        """Stroked arbitrary path."""

    @abstractmethod
    def fill_path(self, commands: List[PathCommand],
                  rule: str = FILL_NONZERO) -> None:
        """Filled arbitrary path under *rule* ([CXC-R-DRAW-FILL-RULE]).

        ``rule`` is ``"nonzero"`` (the default, so every call site that
        passes no rule keeps its behaviour) or ``"evenodd"``.  Any other
        value is a caller error: treat it as ``nonzero`` and warn once per
        process.  A backend that cannot honour the rule fills with its
        native rule and warns once per process
        ([CXC-R-DRAW-PRIMITIVES-ENVELOPE])."""

    # -- Style State --------------------------------------------------------

    @abstractmethod
    def set_fill_color(self, r: int, g: int, b: int, a: int = 255) -> None:
        """Set the current fill color (RGBA 0-255)."""

    @abstractmethod
    def set_stroke_color(self, r: int, g: int, b: int, a: int = 255) -> None:
        """Set the current stroke color (RGBA 0-255)."""

    @abstractmethod
    def set_stroke_width(self, w: float) -> None:
        """Set the current stroke width in logical pixels."""

    @abstractmethod
    def set_linear_gradient(self, x1: float, y1: float,
                            x2: float, y2: float,
                            stops: List[GradientStop]) -> None:
        """Set a linear gradient as fill style."""

    @abstractmethod
    def set_radial_gradient(self, cx: float, cy: float, r: float,
                            stops: List[GradientStop]) -> None:
        """Set a radial gradient as fill style."""

    @abstractmethod
    def set_shadow(self, offset_x: float, offset_y: float,
                   blur: float,
                   color: Tuple[int, int, int, int]) -> None:
        """Configure drop shadow for subsequent draws."""

    @abstractmethod
    def clear_shadow(self) -> None:
        """Remove any active drop shadow."""

    @abstractmethod
    def set_opacity(self, a: float) -> None:
        """Global opacity multiplier (0.0 - 1.0)."""

    # -- Transform & Clip ---------------------------------------------------

    @abstractmethod
    def save(self) -> None:
        """Push graphics state (style + transform)."""

    @abstractmethod
    def restore(self) -> None:
        """Pop graphics state.  Also closes the innermost open
        ``save_layer`` and composites it ([CXC-R-DRAW-SAVE-LAYER])."""

    def save_layer(self, alpha: float) -> None:
        """Push graphics state AND begin a group that composites as ONE
        unit at *alpha* on the matching ``restore()``
        ([CXC-R-DRAW-SAVE-LAYER]).  Overlapping children inside the group
        do not show through each other during a fade.

        This concrete body is the DECLARED DEGRADATION
        ([CXC-R-DRAW-PRIMITIVES-ENVELOPE]) inherited by every backend that
        has not implemented offscreen layers: ``save()`` followed by
        per-paint alpha via ``set_opacity``, with a one-time warning.
        Overlapping children then bleed through each other during a fade;
        non-overlapping content is identical.  (The per-paint alpha relies
        on ``save()``/``restore()`` covering the opacity style state, as
        the contract's ``save()`` says; the generic default cannot read
        the current opacity, so nested degraded layers do not multiply.)
        The Skia backend overrides this with a real layer."""
        warn_degraded("save_layer",
                      "group opacity degraded to per-paint alpha")
        a = clamp_layer_alpha(alpha)
        self.save()
        if a < 1.0:
            self.set_opacity(a)

    @abstractmethod
    def translate(self, dx: float, dy: float) -> None:
        """Translate the origin."""

    @abstractmethod
    def rotate(self, angle: float) -> None:
        """Rotate around the current origin (radians)."""

    @abstractmethod
    def scale(self, sx: float, sy: float) -> None:
        """Scale the coordinate system."""

    @abstractmethod
    def clip_rect(self, x: float, y: float, w: float, h: float) -> None:
        """Restrict drawing to the given rectangle."""

    @abstractmethod
    def clip_round_rect(self, x: float, y: float, w: float, h: float,
                        radius: float) -> None:
        """Restrict drawing to a rounded rectangle."""

    def clip_path(self, commands: List[PathCommand],
                  rule: str = FILL_NONZERO) -> None:
        """Intersect the clip with the interior of *commands* under *rule*
        ([CXC-R-DRAW-CLIP-PATH]), interpreted in the CURRENT transform like
        ``clip_rect``.  The clip lasts until the enclosing ``restore()``
        and only ever narrows.  An EMPTY command list (or a zero-area path)
        is an EMPTY clip: nothing draws until ``restore()``.

        This concrete body is the DECLARED DEGRADATION
        ([CXC-R-DRAW-PRIMITIVES-ENVELOPE]) inherited by every backend that
        has not implemented path clips: ``clip_rect`` to the path's
        bounding box, with a one-time warning (the behaviour an SVG
        clipPath had before this primitive existed).  The box is taken in
        the current user space and handed to ``clip_rect``, which applies
        the current transform; under translate/scale that is exactly the
        device-space bounding box.  The Skia backend overrides this with a
        real anti-aliased path clip."""
        warn_degraded("clip_path", "path clip degraded to its bounding box")
        normalize_fill_rule(rule)
        x0, y0, x1, y1 = path_bounds(commands)
        if x1 <= x0 or y1 <= y0:
            self.clip_rect(0.0, 0.0, 0.0, 0.0)          # empty clip
            return
        self.clip_rect(x0, y0, x1 - x0, y1 - y0)


    # -- Pattern shader ([CXC-R-DRAW-PATTERN-SHADER]) -------------------------
    #
    # These concrete bodies are the DECLARED DEGRADATION
    # ([CXC-R-DRAW-PRIMITIVES-ENVELOPE]) for a backend that has not
    # implemented the primitive.  Recording is done by shadowing the
    # instance's contract methods with a RecordingCanvas's for the span
    # begin_pattern .. end_pattern; the pattern paint is done by shadowing
    # the fill calls with a per-cell replay (each cell inside save, the
    # matrix as translate/rotate/scale, clip_rect on the cell, restore),
    # capped at MAX_PATTERN_CELLS cells per fill.  Hairline seams at cell
    # edges are the known cost.  The Skia backend overrides all three.

    _PATTERN_REC_NAMES = (
        "fill_rect", "stroke_rect", "fill_round_rect", "stroke_round_rect",
        "fill_circle", "stroke_circle", "fill_arc", "stroke_arc",
        "draw_line", "draw_path", "fill_path", "set_fill_color",
        "set_stroke_color", "set_stroke_width", "set_linear_gradient",
        "set_radial_gradient", "set_shadow", "clear_shadow", "set_opacity",
        "save", "restore", "save_layer", "translate", "rotate", "scale",
        "clip_rect", "clip_round_rect", "clip_path", "draw_text",
        "draw_image", "set_pattern_shader")
    _PATTERN_FILL_NAMES = ("fill_path", "fill_rect", "fill_round_rect",
                           "fill_circle", "fill_arc")
    _PATTERN_RESET_NAMES = ("set_fill_color", "set_linear_gradient",
                            "set_radial_gradient")

    def begin_pattern(self, w: float, h: float) -> None:
        """Start recording the calls that follow into ONE pattern tile of
        w x h units, tile origin (0, 0) at the top left
        ([CXC-R-DRAW-PATTERN-SHADER]).  Recorded calls are not drawn.
        ``w`` or ``h`` <= 0 / non-numeric records nothing and the matching
        ``end_pattern()`` returns None (warn once).  A ``begin_pattern``
        while another is recording is ignored with its ``end_pattern``
        (warn once)."""
        d = self.__dict__
        st = d.get("_cxc_pat_rec")
        if st is not None:
            warn_once("pattern-nested",
                      "nested begin_pattern ignored (and its end_pattern)")
            st["depth"] += 1
            return
        ok = pattern_size_ok(w, h)
        if not ok:
            warn_once("pattern-size",
                      f"begin_pattern({w!r}, {h!r}): size <= 0 or "
                      "non-numeric; records nothing, fills paint nothing")
        from .record import RecordingCanvas
        rec = RecordingCanvas()
        saved = {n: d[n] for n in self._PATTERN_REC_NAMES + ("present",)
                 if n in d}
        for n in self._PATTERN_REC_NAMES:
            d[n] = getattr(rec, n)
        cls_present = type(self).present

        def present_closing() -> None:
            warn_once("pattern-open-at-present",
                      "pattern recording left open at present(); closed "
                      "by the backend")
            Canvas._pattern_close(self)
            self.present()
        d["present"] = present_closing
        d["_cxc_pat_rec"] = {"rec": rec, "w": w, "h": h, "ok": ok,
                             "depth": 0, "saved": saved,
                             "present": cls_present}

    def _pattern_close(self) -> Optional[Any]:
        d = self.__dict__
        st = d.pop("_cxc_pat_rec")
        for n in self._PATTERN_REC_NAMES + ("present",):
            d.pop(n, None)
        d.update(st["saved"])
        if not st["ok"]:
            return None
        return DegradedPattern(list(st["rec"].ops), float(st["w"]),
                               float(st["h"]))

    def end_pattern(self) -> Optional[Any]:
        """Stop recording and return the pattern handle (None for a null
        handle).  Without a matching ``begin_pattern``: None, warn once."""
        st = self.__dict__.get("_cxc_pat_rec")
        if st is None:
            warn_once("pattern-end-without-begin",
                      "end_pattern without begin_pattern: null handle")
            return None
        if st["depth"] > 0:
            st["depth"] -= 1
            return None
        return Canvas._pattern_close(self)

    def set_pattern_shader(self, pattern: Any, x: float, y: float,
                           matrix: Any) -> None:
        """Make *pattern* the current fill paint, as ``set_linear_gradient``
        does: style state, popped by ``restore()``.  Cell (i, j) has its
        origin at pattern-space (x + i*w, y + j*h); *matrix* is the six
        numbers [a, b, c, d, e, f] of SVG ``matrix()`` mapping pattern space
        to the user space current at the fill.  A null handle or a
        non-invertible / non-numeric matrix: fills paint nothing (warn
        once).  Fills only; strokes keep the stroke colour."""
        warn_degraded("pattern_shader",
                      "pattern shader degraded to one tile replay per cell "
                      "(hairline seams at cell edges)")
        d = self.__dict__
        if "_cxc_pat_paint" not in d:
            d["_cxc_pat_stack"] = []
            self._pattern_install()
        m = pattern_matrix(matrix)
        if m is None:
            warn_once("pattern-matrix",
                      "set_pattern_shader matrix is not invertible or not "
                      "numeric: fills paint nothing")
        d["_cxc_pat_paint"] = (pattern, x, y, m)

    def _pattern_install(self) -> None:
        d = self.__dict__
        cls = type(self)
        for n in self._PATTERN_FILL_NAMES:
            d[n] = (lambda name: lambda *a: Canvas._pattern_fill(
                self, name, a))(n)
        for n in self._PATTERN_RESET_NAMES:
            def reset(*a, _n=n):
                d["_cxc_pat_paint"] = None
                getattr(cls, _n)(self, *a)
            d[n] = reset

        def save_w(*a, _n="save"):
            d["_cxc_pat_stack"].append(d["_cxc_pat_paint"])
            getattr(cls, _n)(self, *a)

        def save_layer_w(*a):
            d["_cxc_pat_stack"].append(d["_cxc_pat_paint"])
            cls.save_layer(self, *a)

        def restore_w():
            stack = d["_cxc_pat_stack"]
            d["_cxc_pat_paint"] = stack.pop() if stack else None
            cls.restore(self)
            if not stack and d["_cxc_pat_paint"] is None:
                Canvas._pattern_uninstall(self)
        d["save"] = save_w
        d["save_layer"] = save_layer_w
        d["restore"] = restore_w
        d["_cxc_pat_paint"] = None

    def _pattern_uninstall(self) -> None:
        d = self.__dict__
        for n in (self._PATTERN_FILL_NAMES + self._PATTERN_RESET_NAMES
                  + ("save", "save_layer", "restore", "_cxc_pat_paint",
                     "_cxc_pat_stack")):
            d.pop(n, None)

    def _pattern_fill(self, name: str, args: tuple) -> None:
        """A fill under a degraded pattern paint: the tile replayed once
        per cell covering the shape, clipped to the shape and the cell."""
        import math
        d = self.__dict__
        paint = d.get("_cxc_pat_paint")
        cls = type(self)
        if paint is None:                       # paint was reset: plain fill
            getattr(cls, name)(self, *args)
            return
        pattern, x, y, m = paint
        if not isinstance(pattern, DegradedPattern) or m is None:
            return                              # null handle / bad matrix
        if name == "fill_path":
            cmds = list(args[0])
            rule = args[1] if len(args) > 1 else FILL_NONZERO
        elif name == "fill_rect":
            rx, ry, rw, rh = args
            cmds = [MoveTo(rx, ry), LineTo(rx + rw, ry),
                    LineTo(rx + rw, ry + rh), LineTo(rx, ry + rh), Close()]
            rule = FILL_NONZERO
        elif name == "fill_round_rect":
            rx, ry, rw, rh, _rad = args
            cmds = [MoveTo(rx, ry), LineTo(rx + rw, ry),
                    LineTo(rx + rw, ry + rh), LineTo(rx, ry + rh), Close()]
            rule = FILL_NONZERO
        elif name == "fill_circle":
            cmds = _circle_cmds(*args)
            rule = FILL_NONZERO
        else:
            cmds = _sector_cmds(*args)
            rule = FILL_NONZERO
        if not cmds:
            return
        x0, y0, x1, y1 = path_bounds(cmds)
        a, b, c, dd, e, f = m
        det = a * dd - b * c
        inv = (dd / det, -b / det, -c / det, a / det,
               (c * f - dd * e) / det, (b * e - a * f) / det)
        us, vs = [], []
        for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            us.append(inv[0] * px + inv[2] * py + inv[4])
            vs.append(inv[1] * px + inv[3] * py + inv[5])
        w, h = pattern.w, pattern.h
        i0 = math.floor((min(us) - x) / w)
        i1 = max(i0, math.ceil((max(us) - x) / w) - 1)
        j0 = math.floor((min(vs) - y) / h)
        j1 = max(j0, math.ceil((max(vs) - y) / h) - 1)
        if (i1 - i0 + 1) * (j1 - j0 + 1) > MAX_PATTERN_CELLS:
            warn_once("pattern-cell-cap",
                      f"degraded pattern fill needs more than "
                      f"{MAX_PATTERN_CELLS} cells: paints nothing")
            return
        # replay against the class methods (the shadows stay parked)
        parked = {n: d.pop(n) for n in list(self._PATTERN_FILL_NAMES
                                            + self._PATTERN_RESET_NAMES
                                            + ("save", "save_layer",
                                               "restore")) if n in d}
        mops = _svd_ops(m)
        try:
            self.save()
            if name == "fill_round_rect":
                self.clip_round_rect(*args)
            else:
                self.clip_path(cmds, rule)
            for j in range(j0, j1 + 1):
                for i in range(i0, i1 + 1):
                    self.save()
                    for op, oa in mops:
                        getattr(self, op)(*oa)
                    self.translate(x + i * w, y + j * h)
                    self.clip_rect(0.0, 0.0, w, h)
                    for op, oa in pattern.ops:
                        getattr(self, op)(*oa)
                    self.restore()
            self.restore()
        finally:
            d.update(parked)

    # -- Text ---------------------------------------------------------------

    def set_font_scale(self, scale: float) -> None:
        """Set a global font-size MULTIPLIER applied at set_font time
        ([CXC-ICP-S2-FONTSCALE], console personalization).  Default 1.0.

        Part of the contract so a personalized console scales identically on
        every backend; a backend that has not implemented it (or the CYD C++
        canvas, whose set_opacity/decode_image set the no-op-stub precedent)
        simply ignores the multiplier.  The default here is a no-op so every
        non-console scene is byte-identical."""

    @abstractmethod
    def set_font(self, family: str, size: float,
                 weight: str = "regular") -> None:
        """Set the current font.  weight: regular | medium | bold."""

    @abstractmethod
    def draw_text(self, text: str, x: float, y: float,
                  align: str = "left") -> None:
        """Draw text at position.  align: left | center | right."""

    @abstractmethod
    def measure_text(self, text: str) -> TextMetrics:
        """Measure text with the current font."""

    # -- Image --------------------------------------------------------------

    @abstractmethod
    def draw_image(self, image_handle: Any, x: float, y: float,
                   w: float, h: float) -> None:
        """Draw a previously loaded image scaled to the destination rect."""

    @abstractmethod
    def load_image(self, uri: str) -> Any:
        """Load and decode an image. Returns an opaque handle."""

    @abstractmethod
    def decode_image(self, data: bytes) -> Any:
        """Decode raw image bytes (PNG/JPEG) to a backend image handle.

        Promoted to the contract 2026-07-06 ([CXC-R-DRAW] change record):
        the engine AssetManager fetches bytes itself (doc:// documents,
        bus:// payloads) and needs the Layer-1 codec without a URI —
        'asset decoding' is a Layer-1 responsibility per [CXC-R-ARCH].
        Returns None when the bytes are not a decodable image (the widget
        renders its fallback; the screen is never broken).
        """

    # -- Row window and raw row blit ----------------------------------------
    #
    # One call hands finished pixel rows to a canvas, and a second says which
    # rows the current pass keeps.  Both are CONCRETE defaults, so every
    # backend draws such a picture correctly, only slower; a backend that can
    # do better overrides.  (The C++ band canvas is the optimized one:
    # "embedded optimized, desktop by the default implementation".)
    #
    #   get_row_window()
    #       (lo, hi): the inclusive scene rows the current pass keeps; the
    #       default is the whole surface.  None: this backend cannot say.  It
    #       tells a caller which rows it need not produce; blit_rows needs no
    #       window from the caller.
    #   blit_rows(x, y, rows)
    #       draws the PixelRows `rows` with its top-left pixel at (x, y), one
    #       unit square a pixel, under the current clip, transform and
    #       opacity exactly as fill_rect would draw them.  The picture is
    #       opaque, with no gradient or shadow of its own; set_opacity
    #       (global alpha) blends it with what is below.
    #       x and y are ints (a bool is not one, a float is not one), negative or
    #       beyond the surface, up to MAX_PIXEL_ROWS_POS (32767) either way:
    #       what falls outside the surface or the clip is not drawn, and the
    #       rest is.  A position further out is bad input, like the C++
    #       canvases (which cannot take more).  A backend whose row window is
    #       narrower than the surface drops the rows outside it in its own
    #       fill_rect, which the default draws through.  Bad input draws
    #       nothing, before any fill_rect and before any arithmetic on x or y;
    #       an empty picture draws nothing and returns True; anything else
    #       returns True.
    #       A wrong-typed position (None, a str, a float, a bool) raises
    #       TypeError.  Bad picture data (format, size, short buffer, wrong
    #       sign) and a position out of range never raise and answer False.
    #       A TypeError is raised before anything is drawn or saved, so the
    #       canvas is as it was.
    #       The save stack is as it was afterwards.  The caller's fill colour,
    #       shadow and gradient are as they were too: the default does that
    #       through save()/restore(), so it holds only on a backend whose
    #       save()/restore() cover the paint state (as the contract says); a
    #       backend whose save() does not cover it (the Skia canvas's own
    #       save()/restore() cover neither the fill colour, the shadow nor the
    #       gradient) keeps and puts back the paint itself in its blit_rows,
    #       as SkiaCanvas does.  A canvas that inherits the default and whose
    #       save() does not cover the paint does not keep the promise.
    #       Formats: "rgb565be" -- 16 bits a pixel, red 5 / green 6 / blue 5,
    #       the high byte FIRST (the panel's byte order); the bytes are the
    #       bytes, whatever the host's byte order.  Shown with each channel
    #       spread to 8 bits (r = r5 << 3 | r5 >> 2).

    def get_row_window(self) -> Optional[Tuple[int, int]]:
        size = self.get_surface_size()
        if size.height < 1:
            return None
        return (0, int(size.height) - 1)

    def blit_rows(self, x: int, y: int, rows: PixelRows) -> bool:
        return self.blit_rows_default(x, y, rows)

    def blit_rows_default(self, x: int, y: int, rows: PixelRows) -> bool:
        """The generic implementation: runs of equal pixels drawn with
        fill_rect() inside save()/restore() (see blit_rows for what that
        leaves on a backend whose save() does not cover the paint).
        Callable by an override for a case it does not speed up.  It does not look at the row window: a
        rectangle outside the pass is the backend's to drop, and a window in
        scene rows cannot be compared with rows in a transformed space."""
        pos = _blit_position(x, y)          # before any arithmetic on x or y
        if pos is None:
            return False                    # bad input, even for an empty picture
        x, y = pos
        status, view = check_pixel_rows(rows)
        if status != ROWS_OK:
            return status == ROWS_EMPTY
        stride = rows.w * PIXEL_FORMAT_BYTES[rows.format]
        self.save()
        try:
            self.clear_shadow()         # a shadow set by the caller is not the picture's
            for row in range(rows.h):
                line = view[row * stride:(row + 1) * stride]
                for col, run, (r, g, b) in _rgb565be_runs(line, rows.w):
                    self.set_fill_color(r, g, b, 255)
                    self.fill_rect(x + col, y + row, run, 1)
        finally:
            self.restore()
        return True

    # -- Surface ------------------------------------------------------------

    @abstractmethod
    def create_surface(self, width: int, height: int) -> None:
        """Create the drawing surface (window, canvas, framebuffer)."""

    @abstractmethod
    def present(self) -> None:
        """Flush drawing commands to the display."""

    def present_partial(self, rects: List[Tuple[float, float, float, float]]) -> None:
        """Flush ONLY the given damaged sub-rectangles to the display
        ([CXC-R-DRAW-DAMAGE], promoted to the contract 2026-07-20).

        The engine's dirty-region path presents the union of what actually
        changed instead of the whole surface — a keystroke blits only the
        composer field.  Each rect is ``(x, y, w, h)`` in logical pixels.

        This is a CONCRETE default, not an abstractmethod: a backend that
        cannot present sub-regions inherits a correct (if unoptimized)
        full-surface ``present()``, so the damage INFO flows generically
        through the engine while each backend implements as much of the
        partial path as its hardware allows.  A raster/PNG backend has
        nothing to flush; a windowed backend overrides to update only the
        damaged texture sub-rect; an ESP32 framebuffer overrides to push
        only the dirty window over SPI (its single biggest refresh win)."""
        self.present()

    @abstractmethod
    def get_surface_size(self) -> Size:
        """Return the current surface size in logical pixels."""
