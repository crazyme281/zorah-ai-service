"""Procedural labelled dataset (design doc stage 3): every sample is rendered
from (label, seed) by the same renderer the app ships, so ground truth is exact
and the dataset is reproducible and unlimited - no licensing questions, no
memorisation of a fixed set."""
from __future__ import annotations

import numpy as np

from ..render import render_scene
from ..scene import Background, Obj, Scene
from . import labels

# Neutral backdrops: colour must be the class signal, not the background.
BACKDROPS = [(18, 18, 24), (240, 238, 230), (60, 60, 70), (200, 200, 205)]


def make_scene(label: int, rng: np.random.Generator) -> Scene:
    shape, color = labels.decode(label)
    bg = BACKDROPS[int(rng.integers(len(BACKDROPS)))]
    obj = Obj(shape=shape, color=labels.color_rgb(color), color_name=color,
              size=float(rng.uniform(0.55, 0.85)),
              pos=(float(rng.uniform(0.46, 0.54)), float(rng.uniform(0.46, 0.54))))
    return Scene(objects=[obj], background=Background("solid", [bg], "backdrop"), styles=["flat"])


def render_sample(label: int, size: int, seed: int) -> np.ndarray:
    """(size, size, 3) uint8, deterministic in (label, size, seed)."""
    rng = np.random.default_rng([seed, label])
    return render_scene(make_scene(label, rng), size, size, seed=0)


class ShapesDataset:
    """Index -> (image in [-1, 1] as float32 (3, S, S), label). Torch-free by
    design: wrap it with torch.utils.data.DataLoader (it implements the map-style
    protocol: __len__ and __getitem__)."""

    def __init__(self, n: int = 50_000, size: int = 32, seed: int = 0):
        self.n, self.size, self.seed = n, size, seed

    def __len__(self) -> int:
        return self.n

    def __getitem__(self, i: int):
        label = i % labels.N_CLASSES                  # balanced classes
        img = render_sample(label, self.size, self.seed * 1_000_003 + i)
        x = (img.astype(np.float32) / 127.5 - 1.0).transpose(2, 0, 1)
        return x, label
