"""
Image edits built on the convolution engine.

Each operation is a small, named transformation with one strength parameter.
Spatial filters (blur, sharpen, edges, emboss) are convolutions from
imagegen.conv; colour operations are per-pixel matrix maths (a 3x3 colour
matrix for saturation/sepia/greyscale). The input is never trusted: operation
names are whitelisted, strengths are clamped, and sizes are bounded.
"""
from __future__ import annotations

import numpy as np

from . import conv, kernels

MAX_OPS = 8
LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

# name -> (label, default amount, min, max, description)
OPERATIONS: dict[str, dict] = {
    "blur": {"label": "Soften", "default": 0.4, "min": 0.0, "max": 1.0, "desc": "Gaussian blur"},
    "sharpen": {"label": "Sharpen", "default": 0.5, "min": 0.0, "max": 1.0, "desc": "Unsharp mask"},
    "edges": {"label": "Edges", "default": 1.0, "min": 0.0, "max": 1.0, "desc": "Sobel edge map"},
    "emboss": {"label": "Emboss", "default": 0.8, "min": 0.0, "max": 1.0, "desc": "Relief shading"},
    "grayscale": {"label": "Mono", "default": 1.0, "min": 0.0, "max": 1.0, "desc": "Luminance only"},
    "sepia": {"label": "Sepia", "default": 0.8, "min": 0.0, "max": 1.0, "desc": "Warm vintage tone"},
    "duotone": {"label": "Gold tone", "default": 1.0, "min": 0.0, "max": 1.0, "desc": "Black-to-gold map"},
    "brightness": {"label": "Brightness", "default": 0.15, "min": -1.0, "max": 1.0, "desc": "Lift or drop exposure"},
    "contrast": {"label": "Contrast", "default": 0.25, "min": -1.0, "max": 1.0, "desc": "Spread or squeeze tones"},
    "saturation": {"label": "Colour", "default": 0.3, "min": -1.0, "max": 1.0, "desc": "Colour intensity"},
    "vignette": {"label": "Vignette", "default": 0.5, "min": 0.0, "max": 1.0, "desc": "Darken the corners"},
    "pixelate": {"label": "Pixelate", "default": 0.4, "min": 0.0, "max": 1.0, "desc": "Chunky blocks"},
    "posterize": {"label": "Posterize", "default": 0.5, "min": 0.0, "max": 1.0, "desc": "Fewer tones"},
}


class EditError(ValueError):
    pass


def _lum(x: np.ndarray) -> np.ndarray:
    return np.tensordot(LUMA, x, axes=([0], [0]))[None]          # (1, H, W)


def _blend(a: np.ndarray, b: np.ndarray, t: float) -> np.ndarray:
    return a * (1 - t) + b * t


def _scale(x: np.ndarray) -> float:
    return max(x.shape[1], x.shape[2]) / 512.0                   # keep looks resolution-independent


def op_blur(x, amt):
    sigma = (0.4 + 6.0 * amt) * _scale(x)
    return conv.filter_separable(x, kernels.gaussian_1d(sigma))


def op_sharpen(x, amt):
    soft = conv.filter_separable(x, kernels.gaussian_1d(1.2 * _scale(x) + 0.3))
    return x + (1.8 * amt) * (x - soft)


def op_edges(x, amt):
    g = _lum(x)
    gx, gy = conv.filter_channels(g, kernels.SOBEL_X), conv.filter_channels(g, kernels.SOBEL_Y)
    mag = np.clip(np.sqrt(gx * gx + gy * gy) * 1.2, 0, 1)
    return _blend(x, np.repeat(mag, 3, axis=0), amt)


def op_emboss(x, amt):
    g = _lum(x)
    relief = np.clip(conv.filter_channels(g, kernels.EMBOSS) * 0.5 + 0.5, 0, 1)
    return _blend(x, np.repeat(relief, 3, axis=0), amt)


def _color_matrix(x, m, amt):
    out = np.tensordot(m, x, axes=([1], [0]))
    return _blend(x, out, amt)


def op_grayscale(x, amt):
    return _color_matrix(x, np.tile(LUMA, (3, 1)), amt)


def op_sepia(x, amt):
    m = np.array([[0.393, 0.769, 0.189], [0.349, 0.686, 0.168], [0.272, 0.534, 0.131]], dtype=np.float32)
    return _color_matrix(x, m, amt)


def op_duotone(x, amt):
    """Map luminance through a black -> deep gold -> pale gold ramp (the brand tone)."""
    t = np.clip(_lum(x)[0], 0, 1)
    stops = np.array([(8, 8, 10), (168, 110, 19), (247, 220, 146)], dtype=np.float32) / 255
    gold = np.stack([np.interp(t, [0.0, 0.5, 1.0], stops[:, c]) for c in range(3)]).astype(np.float32)
    return _blend(x, gold, amt)


def op_brightness(x, amt):
    return x + amt * 0.5


def op_contrast(x, amt):
    return (x - 0.5) * (1 + amt * 1.2 if amt >= 0 else 1 + amt * 0.9) + 0.5


def op_saturation(x, amt):
    g = _lum(x)
    return g + (x - g) * (1 + amt * 1.5 if amt >= 0 else 1 + amt)


def op_vignette(x, amt):
    _, h, w = x.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = np.hypot((xx - w / 2) / (w / 2), (yy - h / 2) / (h / 2)) / 1.4142
    return x * (1 - amt * 0.75 * np.clip(r, 0, 1) ** 2.2)[None]


def op_pixelate(x, amt):
    _, h, w = x.shape
    b = max(2, int(round((2 + 30 * amt) * _scale(x))))
    hh, ww = -(-h // b) * b, -(-w // b) * b
    xp = np.pad(x, ((0, 0), (0, hh - h), (0, ww - w)), mode="edge")
    small = xp.reshape(3, hh // b, b, ww // b, b).mean(axis=(2, 4))
    return np.repeat(np.repeat(small, b, axis=1), b, axis=2)[:, :h, :w]


def op_posterize(x, amt):
    levels = max(2, int(round(10 - 8 * amt)))
    return np.round(np.clip(x, 0, 1) * (levels - 1)) / (levels - 1)


_FUNCS = {name: globals()[f"op_{name}"] for name in OPERATIONS}


def validate_ops(ops: list[dict]) -> list[tuple[str, float]]:
    if not ops:
        raise EditError("choose at least one edit")
    if len(ops) > MAX_OPS:
        raise EditError(f"at most {MAX_OPS} edits at a time")
    clean = []
    for o in ops:
        name = o.get("op") if isinstance(o, dict) else None
        if name not in OPERATIONS:
            raise EditError(f"unknown edit {name!r}")
        spec = OPERATIONS[name]
        try:
            amt = float(o.get("amount", spec["default"]))
        except (TypeError, ValueError):
            raise EditError("edit amounts must be numbers")
        if amt != amt:                                      # NaN
            raise EditError("edit amounts must be numbers")
        clean.append((name, min(max(amt, spec["min"]), spec["max"])))
    return clean


def apply_ops(img: np.ndarray, ops: list[dict]) -> np.ndarray:
    """(H, W, 3) uint8 + [{"op", "amount"}...] -> (H, W, 3) uint8."""
    clean = validate_ops(ops)
    x = np.ascontiguousarray(img.astype(np.float32).transpose(2, 0, 1) / 255.0)
    for name, amt in clean:
        x = np.clip(_FUNCS[name](x, amt), 0.0, 1.0).astype(np.float32)
    return (x.transpose(1, 2, 0) * 255.0 + 0.5).astype(np.uint8)
