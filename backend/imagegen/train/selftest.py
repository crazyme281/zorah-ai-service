"""Smoke test for the training machine:  python -m imagegen.train.selftest
Checks shapes, a few optimisation steps, EMA, and sampling end to end."""
from __future__ import annotations

import numpy as np
import torch

from ..scene import parse_prompt
from . import labels
from .diffusion_math import ddim_step, make_schedule
from .serve import Sampler, ddim_step_torch
from .trainer import DEFAULTS, alpha_bars_tensor, build_model, ema_update, training_step
from .unet import UNet, param_count


def main():
    cfg = {**DEFAULTS, "base": 16, "n_res": 1}
    m = build_model(cfg)
    x = torch.randn(2, 3, 32, 32)
    out = m(x, torch.tensor([5, 900]), torch.tensor([0, labels.NULL_CLASS]))
    assert out.shape == x.shape, out.shape
    print("forward ok; tiny params", param_count(m), "| default params", param_count(UNet()))

    ab = alpha_bars_tensor(cfg, "cpu")
    opt = torch.optim.AdamW(m.parameters(), lr=1e-3)
    ema = build_model(cfg).eval()
    first = None
    for _ in range(5):
        loss = training_step(m, torch.rand(8, 3, 32, 32) * 2 - 1, torch.randint(0, 36, (8,)), ab, cfg)
        opt.zero_grad(); loss.backward(); opt.step(); ema_update(ema, m, 0.9)
        first = first or loss.item()
        assert torch.isfinite(loss)
    print("train steps ok; loss", first, "->", loss.item())

    sch = make_schedule(cfg["T"], cfg["schedule"])
    xt, eps = np.random.randn(1, 3, 4, 4), np.random.randn(1, 3, 4, 4)
    a = ddim_step(xt, 500, 450, eps, sch, clip_x0=True)
    b = ddim_step_torch(torch.tensor(xt), float(sch.alpha_bars[500]), float(sch.alpha_bars[450]), torch.tensor(eps))
    assert np.allclose(a, b.numpy(), atol=1e-6)
    print("numpy/torch DDIM parity ok")

    s = Sampler(ema, cfg, "selftest")
    img = s.sample(parse_prompt("a red circle"), seed=1, steps=4)
    assert img.shape == (32, 32, 3) and img.dtype == np.uint8
    assert np.array_equal(img, s.sample(parse_prompt("a red circle"), seed=1, steps=4))
    print("sampling ok and reproducible\nALL OK")


if __name__ == "__main__":
    main()
