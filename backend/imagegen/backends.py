"""
Generation backends behind one interface.

  shapes     always available. Deterministic NumPy renderer (scene.py + render.py).
             Closed vocabulary: shapes, colours, sizes, positions, backgrounds,
             styles; anything else is reported back as "not understood".
  diffusion  optional. A conditional U-Net trained with imagegen/train (needs
             torch and a checkpoint). Same closed-vocabulary conditioning.
  hosted     optional. A hosted image model for free-form prompts. Not
             reproducible by seed and not controlled by this app.

A backend that is not configured reports available() == (False, reason) and the
engine skips it - it never pretends.
"""
from __future__ import annotations

import base64
import os
from abc import ABC, abstractmethod

import numpy as np
import requests

import config
from . import pngio
from .render import render_scene
from .scene import parse_prompt, supported_subjects

ALLOWED_STYLES = {"shadow", "glow", "outline", "grain", "shade", "flat"}


class BackendError(RuntimeError):
    pass


class Backend(ABC):
    name = "base"          # id used in API requests and metadata
    label = "Base"         # user-facing engine label (never a vendor name)
    version = "0"
    reproducible = True    # same seed + prompt -> same pixels

    @abstractmethod
    def available(self) -> tuple[bool, str]: ...

    @abstractmethod
    def generate_one(self, prompt: str, width: int, height: int, seed: int,
                     styles: list[str], strict: bool = False) -> tuple[np.ndarray, dict | None]:
        """-> ((H, W, 3) uint8, scene-description-or-None). With strict=True an engine
        must refuse (BackendError) rather than invent something unrelated to the prompt."""

    def info(self) -> dict:
        ok, reason = self.available()
        return {"id": self.name, "label": self.label, "version": self.version,
                "available": ok, "reason": "" if ok else reason, "reproducible": self.reproducible}


class ShapesBackend(Backend):
    name, label, version = "shapes", "Zorah Shapes", "1.0"

    def available(self):
        return True, ""

    def generate_one(self, prompt, width, height, seed, styles, strict=False):
        scene = parse_prompt(prompt)
        if strict and not scene.objects:
            raise BackendError(_cant_draw_message(scene.ignored))
        for s in styles:
            if s in ALLOWED_STYLES and s not in scene.styles:
                scene.styles.append(s)
        return render_scene(scene, width, height, seed), scene.to_dict()


class HostedBackend(Backend):
    """Gemini image generation over REST. Enabled by IMAGEGEN_GEMINI_MODEL."""
    name, label, version = "hosted", "Zorah Photo", "1"
    reproducible = False

    def available(self):
        if not config.IMAGEGEN_GEMINI_MODEL:
            return False, "not configured"
        if not config.API_KEYS.get("gemini"):
            return False, "no API key"
        return True, ""

    def generate_one(self, prompt, width, height, seed, styles, strict=False):
        model = config.IMAGEGEN_GEMINI_MODEL
        text = prompt + (f" Style: {', '.join(styles)}." if styles else "")
        try:
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": config.API_KEYS["gemini"], "Content-Type": "application/json"},
                json={"contents": [{"role": "user", "parts": [{"text": text}]}],
                      "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}},
                timeout=max(config.REQUEST_TIMEOUT, 60),
            )
        except requests.RequestException as e:
            raise BackendError(f"hosted engine unreachable ({type(e).__name__})")
        if resp.status_code >= 400:
            raise BackendError(f"hosted engine returned HTTP {resp.status_code}")
        try:
            parts = resp.json()["candidates"][0]["content"]["parts"]
            data = next(p["inlineData"]["data"] for p in parts if "inlineData" in p)
            arr = pngio.decode_image(base64.b64decode(data))
        except (KeyError, IndexError, StopIteration, ValueError):
            raise BackendError("hosted engine returned no image for that prompt")
        return _fit_cover(arr, width, height), None


class DiffusionBackend(Backend):
    """Conditional diffusion U-Net from imagegen/train. Enabled by IMAGEGEN_DIFFUSION_CKPT."""
    name, label, version = "diffusion", "Zorah Diffusion", "0"

    def __init__(self):
        self._sampler = None

    def available(self):
        path = config.IMAGEGEN_DIFFUSION_CKPT
        if not path:
            return False, "no checkpoint configured"
        if not os.path.isfile(path):
            return False, "checkpoint file not found"
        try:
            import torch  # noqa: F401
        except ImportError:
            return False, "torch is not installed on this service"
        return True, ""

    def _load(self):
        if self._sampler is None:
            from .train.serve import Sampler
            self._sampler = Sampler.load(config.IMAGEGEN_DIFFUSION_CKPT)
            self.version = self._sampler.version
        return self._sampler

    def generate_one(self, prompt, width, height, seed, styles, strict=False):
        scene = parse_prompt(prompt)
        sampler = self._load()
        small = sampler.sample(scene, seed)                      # (S, S, 3) uint8
        arr = pngio.resize(small, width, height)
        return arr, scene.to_dict()


def _cant_draw_message(ignored: list[str]) -> str:
    known = supported_subjects()
    what = f"“{' '.join(ignored[:3])}”" if ignored else "that"
    return (f"I can't draw {what} yet. I can draw things like {', '.join(known['things'])}, "
            f"and shapes like {', '.join(known['shapes'][:6])}, in any colour. Try one of those.")


def _fit_cover(arr: np.ndarray, width: int, height: int) -> np.ndarray:
    """Centre-crop to the target aspect, then resize."""
    h, w = arr.shape[:2]
    target = width / height
    if w / h > target:
        nw = int(round(h * target)); x0 = (w - nw) // 2; arr = arr[:, x0:x0 + nw]
    else:
        nh = int(round(w / target)); y0 = (h - nh) // 2; arr = arr[y0:y0 + nh]
    return pngio.resize(np.ascontiguousarray(arr), width, height)
