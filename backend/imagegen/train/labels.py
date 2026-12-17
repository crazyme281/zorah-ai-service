"""The closed label space the diffusion model is conditioned on (design doc 6.3,
step 1/2: class + attribute conditioning with exactly known ground truth).

ORDER MATTERS: class ids are positions in these lists. Changing them silently
re-labels every existing checkpoint, so training stores LABEL_SPACE in the
checkpoint and serving refuses a mismatch.
"""
from __future__ import annotations

from ..scene import COLORS, Scene

SHAPES = ["circle", "square", "triangle", "star", "hexagon", "heart"]
COLOR_NAMES = ["red", "orange", "yellow", "green", "blue", "purple"]
N_CLASSES = len(SHAPES) * len(COLOR_NAMES)          # 36; the "no condition" token is index N_CLASSES
NULL_CLASS = N_CLASSES
LABEL_SPACE = {"shapes": SHAPES, "colors": COLOR_NAMES}


def encode(shape: str, color: str) -> int:
    return SHAPES.index(shape) * len(COLOR_NAMES) + COLOR_NAMES.index(color)


def decode(label: int) -> tuple[str, str]:
    s, c = divmod(label, len(COLOR_NAMES))
    return SHAPES[s], COLOR_NAMES[c]


def color_rgb(name: str) -> tuple[int, int, int]:
    return COLORS[name]


def scene_to_label(scene: Scene) -> int | None:
    """The class this model can draw for a parsed prompt, or None when the
    prompt is outside what it was trained on (the caller then falls back to
    another engine rather than guessing)."""
    if scene.mode != "shapes" or len(scene.objects) != 1:
        return None
    o = scene.objects[0]
    if o.shape not in SHAPES or o.color_name not in COLOR_NAMES:
        return None
    return encode(o.shape, o.color_name)
