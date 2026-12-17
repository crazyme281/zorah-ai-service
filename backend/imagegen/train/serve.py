"""Load a trained checkpoint and sample from it (used by DiffusionBackend). Requires torch."""
from __future__ import annotations

import numpy as np
import torch

from ..backends import BackendError
from . import labels
from .diffusion_math import ddim_timesteps, make_schedule
from .trainer import build_model


def ddim_step_torch(xt, ab_t, ab_p, eps, eta=0.0, noise=None, clip_x0=True):
    """Torch twin of diffusion_math.ddim_step (parity-tested)."""
    x0 = (xt - (1 - ab_t) ** 0.5 * eps) / ab_t ** 0.5
    if clip_x0:
        x0 = x0.clamp(-1, 1)
        eps = (xt - ab_t ** 0.5 * x0) / (1 - ab_t) ** 0.5
    sigma = eta * ((1 - ab_p) / (1 - ab_t)) ** 0.5 * (1 - ab_t / ab_p) ** 0.5
    out = ab_p ** 0.5 * x0 + max(1 - ab_p - sigma ** 2, 0.0) ** 0.5 * eps
    return out + sigma * noise if sigma > 0 and noise is not None else out


class Sampler:
    def __init__(self, model, cfg, version):
        self.model, self.cfg, self.version = model, cfg, version
        self.sch = make_schedule(cfg["T"], cfg["schedule"])
        self.size = cfg["size"]

    @classmethod
    def load(cls, path: str) -> "Sampler":
        ckpt = torch.load(path, map_location="cpu", weights_only=True)
        cfg = ckpt["config"]
        if cfg.get("labels") != labels.LABEL_SPACE:
            raise BackendError("this checkpoint was trained on a different label space")
        model = build_model(cfg)
        model.load_state_dict(ckpt["ema"])              # sample from the EMA weights
        return cls(model.eval(), cfg, ckpt["version"])

    @torch.no_grad()
    def sample(self, scene, seed: int, steps: int = 50, guidance: float = 3.0, eta: float = 0.0) -> np.ndarray:
        label = labels.scene_to_label(scene)
        if label is None:
            raise BackendError("the diffusion engine only draws one coloured shape "
                               f"({', '.join(labels.SHAPES)} in {', '.join(labels.COLOR_NAMES)})")
        g = torch.Generator().manual_seed(int(seed))
        x = torch.randn(1, 3, self.size, self.size, generator=g)
        y = torch.tensor([label]); y0 = torch.tensor([labels.NULL_CLASS])
        ab = self.sch.alpha_bars
        ts = ddim_timesteps(self.sch.T, steps)
        for i, t in enumerate(ts):
            tt = torch.tensor([int(t)])
            e_c, e_u = self.model(x, tt, y), self.model(x, tt, y0)
            eps = e_u + guidance * (e_c - e_u)             # classifier-free guidance
            ab_p = float(ab[ts[i + 1]]) if i + 1 < len(ts) else 1.0
            noise = torch.randn(x.shape, generator=g) if eta > 0 else None
            x = ddim_step_torch(x, float(ab[t]), ab_p, eps, eta, noise)
        return ((x[0].clamp(-1, 1) + 1) * 127.5).round().byte().permute(1, 2, 0).numpy()
