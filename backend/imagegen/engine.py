"""ImageEngine: validates a request, picks a backend, produces PNGs with
provenance metadata. Knows nothing about HTTP, users or tiers."""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Callable

import config
from . import pngio
from .backends import Backend, BackendError, DiffusionBackend, HostedBackend, ShapesBackend, ALLOWED_STYLES
from .edit import OPERATIONS

SIZE_PRESETS = [
    {"id": "square", "label": "Square", "width": 512, "height": 512},
    {"id": "wide", "label": "Landscape", "width": 768, "height": 512},
    {"id": "tall", "label": "Portrait", "width": 512, "height": 768},
    {"id": "small", "label": "Quick preview", "width": 256, "height": 256},
]
EXAMPLES = [
    "a gold star on a black background, glowing",
    "three small teal circles in a row on a cream background",
    "a big purple heart, sunset",
    "a blue square on the left and a red circle on the right",
    "a gold ring on a dark navy background, soft shadow",
    "abstract waves, aurora",
    "a red car",
    "a house with a tree",
    "a yellow rocket on a night background",
]
MAX_PROMPT_CHARS = 500


class RequestError(ValueError):
    pass


@dataclass
class GenRequest:
    prompt: str
    width: int = 512
    height: int = 512
    seed: int | None = None
    n: int = 1
    styles: list[str] = field(default_factory=list)
    backend: str = "auto"
    strict: bool = False        # refuse instead of improvising when the prompt isn't understood


@dataclass
class GenImage:
    png: bytes
    seed: int
    width: int
    height: int
    engine: str
    engine_label: str
    model_version: str
    reproducible: bool
    scene: dict | None
    elapsed_ms: int


def validate(req: GenRequest) -> GenRequest:
    req.prompt = (req.prompt or "").strip()
    if not req.prompt:
        raise RequestError("describe what you'd like to create")
    if len(req.prompt) > MAX_PROMPT_CHARS:
        raise RequestError(f"keep the description under {MAX_PROMPT_CHARS} characters")
    m = config.IMAGEGEN_MAX_EDGE
    if not (128 <= req.width <= m and 128 <= req.height <= m):
        raise RequestError(f"size must be between 128 and {m} pixels on each side")
    if req.width % 8 or req.height % 8:
        raise RequestError("width and height must be multiples of 8")
    if not (1 <= req.n <= config.IMAGEGEN_MAX_VARIATIONS):
        raise RequestError(f"choose between 1 and {config.IMAGEGEN_MAX_VARIATIONS} variations")
    bad = [s for s in req.styles if s not in ALLOWED_STYLES]
    if bad:
        raise RequestError(f"unknown style {bad[0]!r}")
    if req.seed is not None and not (0 <= req.seed < 2 ** 31 - 64):
        raise RequestError("seed must be a non-negative integer below 2,147,483,584")
    return req


class ImageEngine:
    def __init__(self, backends: list[Backend] | None = None):
        self.backends = backends or [DiffusionBackend(), HostedBackend(), ShapesBackend()]
        self._by_name = {b.name: b for b in self.backends}

    def capabilities(self) -> dict:
        return {
            "engines": [b.info() for b in self.backends],
            "sizes": [s for s in SIZE_PRESETS if max(s["width"], s["height"]) <= config.IMAGEGEN_MAX_EDGE],
            "max_variations": config.IMAGEGEN_MAX_VARIATIONS,
            "max_prompt_chars": MAX_PROMPT_CHARS,
            "styles": sorted(ALLOWED_STYLES),
            "examples": EXAMPLES,
            "edits": [{"id": k, **{x: v[x] for x in ("label", "default", "min", "max", "desc")}}
                      for k, v in OPERATIONS.items()],
        }

    def resolve_backends(self, requested: str) -> list[Backend]:
        if requested != "auto":
            b = self._by_name.get(requested)
            if b is None:
                raise RequestError(f"unknown engine {requested!r}")
            ok, why = b.available()
            if not ok:
                raise RequestError(f"{b.label} isn't available here ({why})")
            return [b]
        order = [x.strip() for x in config.IMAGEGEN_BACKEND_ORDER.split(",") if x.strip()]
        ranked = [self._by_name[n] for n in order if n in self._by_name]
        ranked += [b for b in self.backends if b not in ranked]
        usable = [b for b in ranked if b.available()[0]]
        if not usable:
            raise BackendError("no image engine is available")
        return usable

    def generate(self, req: GenRequest, on_progress: Callable[[int, int], None] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 on_image: Callable[[GenImage], None] | None = None) -> list[GenImage]:
        req = validate(req)
        candidates = self.resolve_backends(req.backend)
        base_seed = req.seed if req.seed is not None else secrets.randbelow(2 ** 31 - 64)
        out: list[GenImage] = []
        for i in range(req.n):
            if cancelled and cancelled():
                break
            seed = base_seed + i
            t0 = time.perf_counter()
            last_err: Exception | None = None
            for b in candidates:
                try:
                    arr, scene = b.generate_one(req.prompt, req.width, req.height, seed, req.styles, req.strict)
                except BackendError as e:
                    last_err = e
                    continue
                version = f"{b.name}-{b.version}"
                png = pngio.encode_png(arr, {"model": version, "seed": seed, "prompt": req.prompt,
                                             "engine": b.name, "size": f"{req.width}x{req.height}"})
                img = GenImage(png, seed, req.width, req.height, b.name, b.label, version,
                               b.reproducible, scene, int((time.perf_counter() - t0) * 1000))
                out.append(img)
                if on_image:
                    on_image(img)
                last_err = None
                break
            if last_err is not None:
                raise last_err
            if on_progress:
                on_progress(i + 1, req.n)
        return out
