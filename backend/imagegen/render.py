"""
Scene -> pixels, using only matrix operations.

How the image is built (all NumPy, no image library):
  * Coordinates are two grids (X, Y). Every shape is a signed-distance function
    over those grids; anti-aliased coverage is clip(0.5 - d, 0, 1) in pixels, so
    edges are analytically smooth with no supersampling.
  * Soft shadows and glow are the object's coverage mask convolved with a
    Gaussian, via conv.filter_separable (two 1-D passes).
  * Backgrounds are linear/radial gradients (dot products of the grids with a
    direction, mapped through colour stops) and, for abstract scenes, fractal
    noise made by bilinear-upsampling small random matrices (U_h @ R @ U_w.T)
    and smoothing with a Gaussian.
  * Work is limited to each object's bounding window, so cost scales with the
    area drawn rather than canvas area x object count.

Determinism: the same (scene, width, height, seed) always yields the same bytes.
"""
from __future__ import annotations

import math

import numpy as np

from . import conv, kernels
from .scene import BACKGROUND_PRESETS, Background, Obj, Scene, RGB, COLORS

AUTO_COLORS = ["red", "orange", "yellow", "green", "teal", "blue", "purple", "pink",
               "coral", "turquoise", "gold", "magenta"]

# Tasteful default backdrops, chosen by seed when the prompt names none.
AUTO_BACKGROUNDS: list[list[RGB]] = [
    [(18, 18, 24), (40, 36, 52)], [(244, 240, 232), (222, 214, 200)],
    [(22, 40, 58), (46, 78, 96)], [(30, 22, 36), (70, 40, 60)],
    [(232, 236, 244), (196, 206, 226)], [(20, 28, 24), (44, 64, 52)],
]


# --------------------------------------------------------------------------
# Signed distance functions (negative inside). All take pixel coordinates
# relative to the shape centre and a radius in pixels.
# --------------------------------------------------------------------------

def _polygon_vertices(n: int, r: float, rot: float = 0.0) -> np.ndarray:
    k = np.arange(n) * 2 * math.pi / n + rot
    return np.stack([r * np.sin(k), -r * np.cos(k)], axis=1)


def sd_polygon(px: np.ndarray, py: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Exact signed distance to a (possibly concave) polygon, vectorised over
    pixels and looping over edges."""
    n = len(v)
    d = (px - v[0, 0]) ** 2 + (py - v[0, 1]) ** 2
    inside = np.ones(px.shape, dtype=bool)
    j = n - 1
    for i in range(n):
        ex, ey = v[j, 0] - v[i, 0], v[j, 1] - v[i, 1]
        wx, wy = px - v[i, 0], py - v[i, 1]
        t = np.clip((wx * ex + wy * ey) / (ex * ex + ey * ey), 0.0, 1.0)
        d = np.minimum(d, (wx - ex * t) ** 2 + (wy - ey * t) ** 2)
        c1, c2, c3 = py >= v[i, 1], py < v[j, 1], ex * wy > ey * wx
        flip = (c1 & c2 & c3) | (~c1 & ~c2 & ~c3)
        inside ^= flip
        j = i
    return np.where(inside, 1.0, -1.0) * np.sqrt(d)


def _sd_box(px, py, hx, hy, rounding=0.0):
    qx, qy = np.abs(px) - (hx - rounding), np.abs(py) - (hy - rounding)
    outside = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0))
    return outside + np.minimum(np.maximum(qx, qy), 0) - rounding


def _heart_vertices(r: float) -> np.ndarray:
    t = np.linspace(0, 2 * math.pi, 72, endpoint=False)
    x = 16 * np.sin(t) ** 3
    y = -(13 * np.cos(t) - 5 * np.cos(2 * t) - 2 * np.cos(3 * t) - np.cos(4 * t))
    pts = np.stack([x, y], axis=1) / 17.0 * r
    pts[:, 1] += r * 0.08
    return pts


def sdf_for(shape: str, px: np.ndarray, py: np.ndarray, r: float) -> np.ndarray:
    if ":" in shape:                       # internal parametric primitives used by composites
        name, *raw = shape.split(":")
        a = [float(x) for x in raw]
        if name == "box":                  # box:half_w:half_h:rounding   (units of r)
            return _sd_box(px, py, a[0] * r, a[1] * r, a[2] * r)
        if name == "trap":                 # trap:bottom_half_w:top_half_w:half_h
            hb, ht, hh = a[0] * r, a[1] * r, a[2] * r
            v = np.array([(-ht, -hh), (ht, -hh), (hb, hh), (-hb, hh)])
            return sd_polygon(px, py, v)
        if name == "ellipse":              # ellipse:rx:ry
            rx, ry = a[0] * r, a[1] * r
            return (np.hypot(px / rx, py / ry) - 1.0) * min(rx, ry)
        raise ValueError(f"unknown primitive {shape!r}")
    if shape == "circle":
        return np.hypot(px, py) - r
    if shape == "square":
        return _sd_box(px, py, r * 0.8, r * 0.8, r * 0.12)
    if shape == "rectangle":
        return _sd_box(px, py, r * 1.05, r * 0.65, r * 0.1)
    if shape == "diamond":
        return sd_polygon(px, py, _polygon_vertices(4, r))
    if shape == "triangle":
        v = _polygon_vertices(3, r)
        v[:, 1] += r * 0.25                      # centre the centroid
        return sd_polygon(px, py, v)
    if shape == "pentagon":
        return sd_polygon(px, py, _polygon_vertices(5, r))
    if shape == "hexagon":
        return sd_polygon(px, py, _polygon_vertices(6, r))
    if shape == "star":
        outer, inner = _polygon_vertices(5, r), _polygon_vertices(5, r * 0.42, math.pi / 5)
        v = np.empty((10, 2)); v[0::2], v[1::2] = outer, inner
        return sd_polygon(px, py, v)
    if shape == "heart":
        return sd_polygon(px, py, _heart_vertices(r))
    if shape == "ring":
        return np.abs(np.hypot(px, py) - r * 0.8) - r * 0.2
    if shape == "cross":
        return np.minimum(_sd_box(px, py, r * 0.9, r * 0.3, r * 0.05),
                          _sd_box(px, py, r * 0.3, r * 0.9, r * 0.05))
    if shape == "crescent":
        return np.maximum(np.hypot(px, py) - r, -(np.hypot(px - r * 0.5, py - r * 0.1) - r * 0.82))
    raise ValueError(f"unknown shape {shape!r}")


# --------------------------------------------------------------------------
# Composite objects: a few shapes arranged in a local frame (units of the object
# radius r, y pointing down). A part is (shape, dx, dy, size_factor, colour, alpha);
# colour None means "the object's main colour". Parametric shapes (box:/trap:/
# ellipse:) take their dimensions in units of r; plain shapes use size_factor * r.
# --------------------------------------------------------------------------

WINDOW = (186, 220, 245)
DARK = (28, 28, 32)
SILVER = (196, 200, 208)
BROWN = (112, 72, 42)
GREEN = (62, 150, 72)
ROOF = (150, 52, 46)
WATER = (60, 130, 200)
SHADOW = (0, 0, 0)

COMPOSITES: dict[str, list[tuple]] = {
    "car": [
        ("ellipse:0.95:0.08", 0, 0.76, 1, SHADOW, 0.25),
        ("box:1.0:0.27:0.13", 0, 0.2, 1, None, 1),
        ("trap:0.6:0.38:0.24", -0.05, -0.2, 1, None, 1),
        ("trap:0.5:0.31:0.16", -0.05, -0.22, 1, WINDOW, 1),
        ("box:0.025:0.16:0", -0.05, -0.22, 1, DARK, 1),
        ("circle", -0.58, 0.5, 0.27, DARK, 1), ("circle", 0.58, 0.5, 0.27, DARK, 1),
        ("circle", -0.58, 0.5, 0.12, SILVER, 1), ("circle", 0.58, 0.5, 0.12, SILVER, 1),
        ("circle", 0.93, 0.12, 0.07, (255, 225, 120), 1), ("circle", -0.95, 0.12, 0.07, (220, 40, 40), 1),
    ],
    "house": [
        ("ellipse:0.9:0.07", 0, 0.72, 1, SHADOW, 0.22),
        ("box:0.1:0.22:0", 0.42, -0.5, 1, (120, 80, 70), 1),
        ("box:0.7:0.45:0.03", 0, 0.25, 1, None, 1),
        ("trap:0.95:0.05:0.3", 0, -0.35, 1, ROOF, 1),
        ("box:0.14:0.25:0.02", 0, 0.45, 1, BROWN, 1),
        ("box:0.12:0.12:0.02", -0.4, 0.2, 1, WINDOW, 1), ("box:0.12:0.12:0.02", 0.4, 0.2, 1, WINDOW, 1),
    ],
    "tree": [
        ("ellipse:0.55:0.07", 0, 0.92, 1, SHADOW, 0.22),
        ("box:0.12:0.45:0.02", 0, 0.47, 1, BROWN, 1),
        ("circle", 0, -0.25, 0.5, None, 1),
        ("circle", -0.38, -0.02, 0.4, None, 1), ("circle", 0.38, -0.02, 0.4, None, 1),
    ],
    "flower": [
        ("box:0.04:0.6:0", 0, 0.4, 1, GREEN, 1),
        ("ellipse:0.22:0.08", 0.22, 0.5, 1, GREEN, 1),
        *[("circle", 0.3 * math.cos(k * math.pi / 3), -0.35 + 0.3 * math.sin(k * math.pi / 3), 0.2, None, 1)
          for k in range(6)],
        ("circle", 0, -0.35, 0.16, (250, 205, 40), 1),
    ],
    "rocket": [
        ("trap:0.14:0.02:0.2", 0, 0.8, 1, (245, 130, 32), 1),
        ("trap:0.3:0.02:0.2", -0.32, 0.45, 1, (220, 50, 47), 1), ("trap:0.3:0.02:0.2", 0.32, 0.45, 1, (220, 50, 47), 1),
        ("box:0.27:0.6:0.27", 0, 0, 1, None, 1),
        ("box:0.27:0.06:0", 0, 0.3, 1, (220, 50, 47), 1),
        ("circle", 0, -0.15, 0.19, SILVER, 1), ("circle", 0, -0.15, 0.14, (60, 130, 220), 1),
    ],
    "boat": [
        ("box:0.03:0.5:0", 0, -0.2, 1, BROWN, 1),
        ("trap:0.33:0.02:0.4", 0.33, -0.15, 1, (245, 245, 245), 1),
        ("trap:0.25:0.02:0.3", -0.28, -0.05, 1, (240, 228, 200), 1),
        ("trap:0.5:0.85:0.18", 0, 0.45, 1, None, 1),
        ("ellipse:1.0:0.13", 0, 0.68, 1, WATER, 1),
    ],
    "mountain": [
        ("ellipse:1.0:0.07", 0, 0.72, 1, SHADOW, 0.2),
        ("trap:0.7:0.01:0.4", 0.6, 0.3, 1, (92, 98, 118), 1),
        ("trap:1.0:0.01:0.65", 0, 0.05, 1, None, 1),
        ("trap:0.3:0.01:0.22", 0, -0.38, 1, (246, 248, 252), 1),
    ],
    "fish": [
        ("ellipse:0.2:0.3", -0.82, 0, 1, None, 1),
        ("ellipse:0.75:0.45", 0, 0, 1, None, 1),
        ("ellipse:0.14:0.2", -0.05, 0.42, 1, None, 1),
        ("circle", 0.45, -0.1, 0.09, (250, 250, 250), 1), ("circle", 0.47, -0.1, 0.045, (20, 20, 20), 1),
    ],
    "balloon": [
        ("box:0.01:0.4:0", 0, 0.68, 1, (90, 90, 96), 1),
        ("trap:0.1:0.01:0.08", 0, 0.58, 1, None, 1),
        ("ellipse:0.62:0.76", 0, -0.2, 1, None, 1),
        ("ellipse:0.1:0.2", -0.25, -0.42, 1, (255, 255, 255), 0.35),
    ],
    "cloud": [
        ("box:0.85:0.28:0.28", 0, 0.15, 1, None, 1),
        ("circle", -0.45, 0.02, 0.35, None, 1), ("circle", 0, -0.12, 0.5, None, 1),
        ("circle", 0.5, 0.0, 0.38, None, 1),
    ],
}
# default main colour (None = picked from the seed) and how large to draw relative to a plain shape
COMPOSITE_COLOR = {"car": None, "house": "beige", "tree": "green", "flower": None, "rocket": "white",
                   "boat": "red", "mountain": "gray", "fish": "orange", "balloon": None, "cloud": "white"}
COMPOSITE_SCALE = 1.45
# composites that stand on the ground: bottom extent in units of r, ground colour
GROUND = {"car": (0.8, (74, 76, 86)), "house": (0.74, (96, 160, 84)), "tree": (0.96, (96, 160, 84)),
          "flower": (1.0, (96, 160, 84)), "mountain": (0.74, (96, 160, 84))}


# --------------------------------------------------------------------------
# Backgrounds
# --------------------------------------------------------------------------

def _ramp(t: np.ndarray, stops: list[RGB]) -> np.ndarray:
    """Map t in [0,1] through evenly spaced colour stops -> (H, W, 3) float."""
    pos = np.linspace(0.0, 1.0, len(stops))
    cols = np.asarray(stops, dtype=np.float32) / 255.0
    return np.stack([np.interp(t, pos, cols[:, c]) for c in range(3)], axis=-1).astype(np.float32)


def smooth_noise(h: int, w: int, cells: int, rng: np.random.Generator) -> np.ndarray:
    """Random lattice -> bilinear upsample (matrix product) -> Gaussian smooth."""
    ch, cw = max(2, cells), max(2, int(round(cells * w / h)))
    field = conv.resize_bilinear(rng.random((ch, cw), dtype=np.float32), h, w)
    sigma = max(h, w) / (cells * 4.0)
    return conv.filter_separable(field[None], kernels.gaussian_1d(sigma))[0]


def fractal_noise(h: int, w: int, rng: np.random.Generator, octaves: int = 4, base_cells: int = 3) -> np.ndarray:
    total, amp, norm = np.zeros((h, w), dtype=np.float32), 1.0, 0.0
    for o in range(octaves):
        total += amp * smooth_noise(h, w, base_cells * 2 ** o, rng)
        norm += amp
        amp *= 0.5
    total /= norm
    lo, hi = float(total.min()), float(total.max())
    return (total - lo) / max(hi - lo, 1e-6)


def render_background(bg: Background, h: int, w: int, rng: np.random.Generator) -> np.ndarray:
    stops = list(bg.stops)
    if bg.kind == "auto" or not stops:
        stops = AUTO_BACKGROUNDS[int(rng.integers(len(AUTO_BACKGROUNDS)))]
        kind = "gradient"
    else:
        kind = bg.kind
    if kind == "solid" or len(stops) == 1:
        return np.broadcast_to(np.asarray(stops[0], dtype=np.float32) / 255.0, (h, w, 3)).copy()
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    angle = float(rng.uniform(-0.35, 0.35)) if bg.kind in ("auto", "preset") else 0.0
    dx, dy = math.sin(angle), math.cos(angle)
    t = ((xx - w / 2) * dx + (yy - h / 2) * dy) / (abs(w * dx) + abs(h * dy)) + 0.5
    img = _ramp(np.clip(t, 0, 1), stops)
    if bg.name in ("night", "midnight", "space"):
        stars = (rng.random((h, w)) > 0.9985).astype(np.float32)
        stars = conv.filter_separable(stars[None], kernels.gaussian_1d(0.8))[0]
        img = 1 - (1 - img) * (1 - np.clip(stars * 4.0, 0, 1)[..., None])
    return img


def render_abstract(h: int, w: int, palette: list[RGB], rng: np.random.Generator,
                    background: Background) -> np.ndarray:
    """No shapes were asked for: layered fractal fields through a colour ramp."""
    stops = list(palette) if len(palette) >= 2 else (
        list(background.stops) if len(background.stops) >= 2 else
        [(12, 14, 30), (70, 50, 140), (210, 120, 90), (250, 210, 140)])
    a, b = fractal_noise(h, w, rng), fractal_noise(h, w, rng, base_cells=2)
    t = np.clip(0.65 * a + 0.35 * b, 0, 1)
    t = t * t * (3 - 2 * t)                                   # smoothstep for richer contrast
    return _ramp(t, stops)


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------

def _layout(objs: list[Obj], layout: str, w: int, h: int, rng: np.random.Generator,
            jitter: float) -> list[tuple[float, float, float]]:
    """-> per-object (cx_px, cy_px, radius_px), every object fully inside the canvas."""
    unit = min(w, h) / 2
    free = [i for i, o in enumerate(objs) if o.pos is None]
    explicit = [i for i in range(len(objs)) if i not in free]
    m = len(free)

    # Slot centres (fractions) for the auto-placed objects.
    slots: dict[int, tuple[float, float]] = {}
    if m == 1:
        slots[free[0]] = (0.5, 0.5)
    elif m:
        if layout == "scatter":
            for i in free:
                slots[i] = (float(rng.uniform(0.15, 0.85)), float(rng.uniform(0.15, 0.85)))
        elif layout in ("auto", "row") and m <= 3:
            for k, i in enumerate(free):
                slots[i] = ((k + 1) / (m + 1), 0.5)
        else:
            cols = math.ceil(math.sqrt(m * w / h))
            rows = math.ceil(m / cols)
            for k, i in enumerate(free):
                r_, c_ = divmod(k, cols)
                slots[i] = ((c_ + 1) / (cols + 1), (r_ + 1) / (rows + 1))

    # Radii: shrink auto-placed neighbours so they do not overlap each other.
    cap = unit * 0.95
    if m > 1:
        sx = w / (math.ceil(math.sqrt(m * w / h)) + 1) if m > 3 else w / (m + 1)
        cap = min(cap, 0.42 * min(sx, h * 0.9))
    radii = []
    for i, o in enumerate(objs):
        r = o.size * unit * (COMPOSITE_SCALE if o.shape in COMPOSITES else 1.0) * (1 + jitter * float(rng.uniform(-1, 1)))
        radii.append(max(min(r, cap * (COMPOSITE_SCALE if o.shape in COMPOSITES else 1.0)) if i in slots else r, 2.0))
    centres: dict[int, tuple[float, float]] = {}
    for i in explicit:
        fx, fy = objs[i].pos or (0.5, 0.5)
        centres[i] = (fx * w, fy * h)
    # Greedy: an auto slot that collides with an explicitly placed object moves to
    # the open spot (on a coarse grid) farthest from everything already placed.
    candidates = [((a + 0.5) / 9 * w, (b + 0.5) / 5 * h) for a in range(9) for b in range(5)]
    for i in free:
        cx, cy = slots[i][0] * w, slots[i][1] * h
        clash = any(math.hypot(cx - px, cy - py) < 0.9 * (radii[i] + radii[j])
                    for j, (px, py) in centres.items())
        if clash:
            cx, cy = max(candidates, key=lambda c: min(
                [math.hypot(c[0] - px, c[1] - py) - radii[j] for j, (px, py) in centres.items()] or [1e9]))
        centres[i] = (cx, cy)

    out = []
    for i in range(len(objs)):
        cx, cy = centres[i]
        r = radii[i]
        cx += jitter * unit * float(rng.uniform(-1, 1)) * 0.3
        cy += jitter * unit * float(rng.uniform(-1, 1)) * 0.3
        r = min(r, 0.48 * min(w, h) * 1.0)                 # never larger than the canvas allows
        pad = r * 1.08
        cx = min(max(cx, pad), w - pad)                    # nudge inside rather than clip
        cy = min(max(cy, pad), h - pad)
        out.append((cx, cy, r))
    return out


# --------------------------------------------------------------------------
# Drawing
# --------------------------------------------------------------------------

def _shift(a: np.ndarray, dy: int, dx: int) -> np.ndarray:
    """Translate a 2-D array, filling vacated pixels with zeros (np.roll would
    wrap content from one edge to the other and draw a stray stripe)."""
    out = np.zeros_like(a)
    h, w = a.shape
    ys, yd = (slice(0, h - dy), slice(dy, h)) if dy >= 0 else (slice(-dy, h), slice(0, h + dy))
    xs, xd = (slice(0, w - dx), slice(dx, w)) if dx >= 0 else (slice(-dx, w), slice(0, w + dx))
    if h - abs(dy) > 0 and w - abs(dx) > 0:
        out[yd, xd] = a[ys, xs]
    return out


def _window(cx: float, cy: float, extent: float, w: int, h: int):
    x0, x1 = max(0, int(cx - extent)), min(w, int(cx + extent) + 1)
    y0, y1 = max(0, int(cy - extent)), min(h, int(cy + extent) + 1)
    return y0, y1, x0, x1


def _draw_object(canvas: np.ndarray, o: Obj, cx: float, cy: float, r: float,
                 color: RGB, styles: set[str], rng: np.random.Generator) -> None:
    h, w = canvas.shape[:2]
    unit = min(w, h) / 2
    shadow = "shadow" in styles
    glow = "glow" in styles
    sigma_glow = 0.10 * unit
    margin = r * 1.25 + (3 * sigma_glow if glow else 0) + (0.12 * unit + 3 * 0.05 * unit if shadow else 0)
    y0, y1, x0, x1 = _window(cx, cy, margin, w, h)
    if y1 <= y0 or x1 <= x0:
        return
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    px, py = xx - cx, yy - cy
    rot = (float(rng.uniform(0.25, 0.6)) * (1 if rng.random() < 0.5 else -1)) if o.tilt else 0.0
    if rot:
        c, s = math.cos(rot), math.sin(rot)
        px, py = c * px + s * py, -s * px + c * py
    d = sdf_for(o.shape, px, py, r)
    cov = np.clip(0.5 - d, 0.0, 1.0).astype(np.float32) * np.float32(o.alpha)
    col = np.asarray(color, dtype=np.float32) / 255.0
    region = canvas[y0:y1, x0:x1]

    if shadow:
        off_x, off_y = int(round(0.03 * unit)), int(round(0.06 * unit))
        sh = _shift(cov, off_y, off_x)
        sh = conv.filter_separable(sh[None], kernels.gaussian_1d(0.05 * unit))[0]
        region *= (1.0 - 0.38 * sh)[..., None]
    if glow:
        g = conv.filter_separable(cov[None], kernels.gaussian_1d(sigma_glow))[0]
        region[:] = 1.0 - (1.0 - region) * (1.0 - np.clip(g * 1.4, 0, 1)[..., None] * col * 0.9)

    if "outline" in styles:
        thick = max(2.0, 0.035 * unit)
        a = np.clip(0.5 - (np.abs(d) - thick / 2), 0.0, 1.0)[..., None]
        region[:] = region * (1 - a) + col * a
        return

    fill = np.broadcast_to(col, cov.shape + (3,)).copy()
    if "shade" in styles:
        top_light = 1.10 - 0.22 * np.clip((py / max(r, 1)) * 0.5 + 0.5, 0, 1)
        bevel = 0.82 + 0.18 * np.clip(-d / (0.4 * r), 0, 1)
        fill = np.clip(fill * (top_light * bevel)[..., None], 0, 1)
    a = cov[..., None]
    region[:] = region * (1 - a) + fill * a


def _draw_ground(canvas: np.ndarray, objs: list[Obj], geometry: list[tuple[float, float, float]]) -> None:
    """A ground band under the lowest grounded object (road for cars, grass otherwise)."""
    h = canvas.shape[0]
    best_y, colour = -1.0, None
    for o, (cx, cy, r) in zip(objs, geometry):
        if o.shape in GROUND:
            base, col = GROUND[o.shape]
            if cy + base * r > best_y:
                best_y, colour = cy + base * r, col
    y0 = int(min(max(best_y, 0), h - 1))
    if colour is None or y0 >= h - 1:
        return
    rows = h - y0
    fade = np.linspace(1.0, 0.82, rows, dtype=np.float32)[:, None, None]
    canvas[y0:] = (np.asarray(colour, dtype=np.float32) / 255.0)[None, None, :] * fade


def render_scene(scene: Scene, width: int, height: int, seed: int = 0) -> np.ndarray:
    """Render to an (H, W, 3) uint8 array. Deterministic in (scene, size, seed)."""
    rng = np.random.default_rng(seed)
    h, w = int(height), int(width)

    if scene.mode == "abstract" or not scene.objects:
        canvas = render_abstract(h, w, scene.palette, rng, scene.background)
    else:
        bg = scene.background
        grounded = [o for o in scene.objects if o.shape in GROUND]
        if bg.kind == "auto" and grounded:                 # things that stand on the ground get a sky
            bg = Background("gradient", list(BACKGROUND_PRESETS["sky"]), "sky")
        canvas = render_background(bg, h, w, rng)
        styles = set(scene.styles)
        if "flat" in styles:
            styles -= {"shadow", "shade"}
        elif not (styles & {"outline"}):
            styles |= {"shadow", "shade"}
        jitter = 0.0 if seed == 0 else 0.06
        geometry = _layout(scene.objects, scene.layout, w, h, rng, jitter)
        if bg.kind != "solid" and scene.background.kind == "auto" and grounded:
            _draw_ground(canvas, scene.objects, geometry)
        auto_pool = list(AUTO_COLORS)
        rng.shuffle(auto_pool)
        for k, (o, (cx, cy, r)) in enumerate(zip(scene.objects, geometry)):
            all_styles = styles | set(o.styles)
            if o.shape in COMPOSITES:
                default = COMPOSITE_COLOR[o.shape]
                main = o.color or COLORS[default or auto_pool[k % len(auto_pool)]]
                for shape, dx, dy, f, col, alpha in COMPOSITES[o.shape]:
                    rr = r if ":" in shape else r * f
                    _draw_object(canvas, Obj(shape, alpha=alpha), cx + dx * r, cy + dy * r, rr,
                                 col or main, all_styles - {"shadow"}, rng)
            else:
                color = o.color or COLORS[auto_pool[k % len(auto_pool)]]
                _draw_object(canvas, o, cx, cy, r, color, all_styles, rng)

    if "grain" in scene.styles:
        canvas = canvas + rng.normal(0, 0.03, canvas.shape).astype(np.float32)
    return (np.clip(canvas, 0, 1) * 255.0 + 0.5).astype(np.uint8)
