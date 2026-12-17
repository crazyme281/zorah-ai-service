"""Training loop (design doc 6.4). Requires torch.

    python -m imagegen.train.trainer --steps 20000 --name shapes32

Noise-prediction loss, AdamW 2e-4, grad-clip 1.0, EMA weights, 10% condition
dropout for classifier-free guidance, checkpoints that are never overwritten.
Run from the backend/ directory. A CUDA GPU is strongly recommended.
"""
from __future__ import annotations

import argparse
import copy
import os
import time

import numpy as np
import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

from . import labels
from .dataset import ShapesDataset
from .diffusion_math import make_schedule
from .unet import UNet, param_count

DEFAULTS = dict(name="shapes32", size=32, steps=20_000, batch=128, lr=2e-4, T=1000, schedule="linear",
                p_uncond=0.1, ema_decay=0.999, ckpt_every=2_000, dataset_size=50_000, seed=0, workers=2,
                base=64, mults=(1, 2, 2), n_res=2)


def alpha_bars_tensor(cfg, device):
    return torch.tensor(make_schedule(cfg["T"], cfg["schedule"]).alpha_bars, dtype=torch.float32, device=device)


def training_step(model, x0, y, ab, cfg):
    """One noise-prediction loss evaluation. Separated so tests can call it."""
    b = x0.shape[0]
    y = torch.where(torch.rand(b, device=x0.device) < cfg["p_uncond"],
                    torch.full_like(y, labels.NULL_CLASS), y)
    t = torch.randint(0, cfg["T"], (b,), device=x0.device)
    eps = torch.randn_like(x0)
    a = ab[t][:, None, None, None]
    xt = a.sqrt() * x0 + (1 - a).sqrt() * eps
    return F.mse_loss(model(xt, t, y), eps)


@torch.no_grad()
def ema_update(ema, model, decay):
    for pe, pm in zip(ema.parameters(), model.parameters()):
        pe.mul_(decay).add_(pm.detach(), alpha=1 - decay)


def build_model(cfg):
    return UNet(base=cfg["base"], mults=tuple(cfg["mults"]), n_res=cfg["n_res"], n_classes=labels.N_CLASSES)


def save_checkpoint(path, model, ema, opt, step, cfg):
    if os.path.exists(path):
        raise FileExistsError(f"{path} exists; checkpoints are never overwritten")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    torch.save({"model": model.state_dict(), "ema": ema.state_dict(), "opt": opt.state_dict(), "step": step,
                "config": {**cfg, "labels": labels.LABEL_SPACE}, "version": f"{cfg['name']}-s{step}"}, path)


def train(cfg):
    torch.manual_seed(cfg["seed"]); np.random.seed(cfg["seed"])
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = build_model(cfg).to(device)
    ema = copy.deepcopy(model).eval().requires_grad_(False)
    opt = torch.optim.AdamW(model.parameters(), lr=cfg["lr"])
    ab = alpha_bars_tensor(cfg, device)
    loader = DataLoader(ShapesDataset(cfg["dataset_size"], cfg["size"], cfg["seed"]), batch_size=cfg["batch"],
                        shuffle=True, num_workers=cfg["workers"], drop_last=True)
    print(f"device={device} params={param_count(model):,}")
    step, t0 = 0, time.time()
    while step < cfg["steps"]:
        for x0, y in loader:
            loss = training_step(model, x0.to(device), y.to(device), ab, cfg)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            ema_update(ema, model, cfg["ema_decay"])
            step += 1
            if step % 100 == 0:
                print(f"step {step} loss {loss.item():.4f} ({time.time() - t0:.0f}s)")
            if step % cfg["ckpt_every"] == 0 or step == cfg["steps"]:
                save_checkpoint(f"checkpoints/{cfg['name']}-s{step}.pt", model, ema, opt, step, cfg)
            if step >= cfg["steps"]:
                break
    return model, ema


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    for k, v in DEFAULTS.items():
        if not isinstance(v, tuple):
            ap.add_argument(f"--{k}", type=type(v), default=v)
    args = vars(ap.parse_args())
    train({**DEFAULTS, **args})
