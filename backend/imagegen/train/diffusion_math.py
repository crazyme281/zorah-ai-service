"""Diffusion formulas from the design document (section 6.1), in plain NumPy.

Kept separate from the PyTorch code on purpose: these equations are the part
that is easiest to get subtly wrong and hardest to notice, so they are tested
here against exact identities (see tests/test_imagegen_train.py), and the torch
sampler is tested for parity against these functions.

Notation: alpha_t = 1 - beta_t, abar_t = prod_{s<=t} alpha_s, t = 0 .. T-1.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Schedule:
    betas: np.ndarray
    alphas: np.ndarray
    alpha_bars: np.ndarray

    @property
    def T(self) -> int:
        return len(self.betas)


def make_schedule(T: int = 1000, kind: str = "linear", beta_start: float = 1e-4,
                  beta_end: float = 0.02, s: float = 0.008) -> Schedule:
    """'linear' is the original DDPM setting; 'cosine' is Nichol & Dhariwal (2021)."""
    if kind == "linear":
        betas = np.linspace(beta_start, beta_end, T, dtype=np.float64)
    elif kind == "cosine":
        steps = np.arange(T + 1, dtype=np.float64) / T
        f = np.cos((steps + s) / (1 + s) * np.pi / 2) ** 2
        betas = np.clip(1.0 - f[1:] / f[:-1], 0.0, 0.999)
    else:
        raise ValueError(f"unknown schedule {kind!r}")
    alphas = 1.0 - betas
    return Schedule(betas, alphas, np.cumprod(alphas))


def _bc(a, like):
    """Reshape per-sample scalars (B,) so they broadcast over (B, ...)."""
    a = np.asarray(a, dtype=np.float64)
    return a.reshape(a.shape + (1,) * (like.ndim - a.ndim)) if a.ndim else a


def q_sample(x0: np.ndarray, t, eps: np.ndarray, sch: Schedule) -> np.ndarray:
    """Forward process in closed form: x_t = sqrt(abar_t) x_0 + sqrt(1 - abar_t) eps."""
    ab = _bc(sch.alpha_bars[t], x0)
    return np.sqrt(ab) * x0 + np.sqrt(1.0 - ab) * eps


def predict_x0(xt: np.ndarray, t, eps: np.ndarray, sch: Schedule) -> np.ndarray:
    ab = _bc(sch.alpha_bars[t], xt)
    return (xt - np.sqrt(1.0 - ab) * eps) / np.sqrt(ab)


def posterior_mean_coefs(t: int, sch: Schedule) -> tuple[float, float]:
    """q(x_{t-1} | x_t, x_0) has mean  c0 * x_0 + ct * x_t."""
    ab_t = sch.alpha_bars[t]
    ab_prev = sch.alpha_bars[t - 1] if t > 0 else 1.0
    c0 = np.sqrt(ab_prev) * sch.betas[t] / (1.0 - ab_t)
    ct = np.sqrt(sch.alphas[t]) * (1.0 - ab_prev) / (1.0 - ab_t)
    return float(c0), float(ct)


def ddpm_step(xt: np.ndarray, t: int, eps: np.ndarray, sch: Schedule,
              noise: np.ndarray | None = None) -> np.ndarray:
    """x_{t-1} = 1/sqrt(alpha_t) (x_t - (1-alpha_t)/sqrt(1-abar_t) eps) + sigma_t z, sigma_t^2 = beta_t."""
    mean = (xt - (1.0 - sch.alphas[t]) / np.sqrt(1.0 - sch.alpha_bars[t]) * eps) / np.sqrt(sch.alphas[t])
    if t == 0:
        return mean
    z = noise if noise is not None else np.random.standard_normal(xt.shape)
    return mean + np.sqrt(sch.betas[t]) * z


def ddim_timesteps(T: int, steps: int) -> np.ndarray:
    """A descending subsequence of 0..T-1 with `steps` entries, ending at 0."""
    ts = np.unique(np.linspace(0, T - 1, steps).round().astype(int))
    return ts[::-1].copy()


def ddim_step(xt: np.ndarray, t: int, t_prev: int, eps: np.ndarray, sch: Schedule,
              eta: float = 0.0, noise: np.ndarray | None = None, clip_x0: bool = False) -> np.ndarray:
    """One DDIM update from step t to t_prev (t_prev = -1 means 'the clean image').
    eta = 0 is deterministic; eta = 1 recovers DDPM-like stochasticity."""
    ab_t = sch.alpha_bars[t]
    ab_p = sch.alpha_bars[t_prev] if t_prev >= 0 else 1.0
    x0 = (xt - np.sqrt(1.0 - ab_t) * eps) / np.sqrt(ab_t)
    if clip_x0:
        x0 = np.clip(x0, -1.0, 1.0)
        eps = (xt - np.sqrt(ab_t) * x0) / np.sqrt(1.0 - ab_t)
    sigma = eta * np.sqrt((1.0 - ab_p) / (1.0 - ab_t)) * np.sqrt(1.0 - ab_t / ab_p)
    out = np.sqrt(ab_p) * x0 + np.sqrt(max(1.0 - ab_p - sigma ** 2, 0.0)) * eps
    if sigma > 0:
        z = noise if noise is not None else np.random.standard_normal(xt.shape)
        out = out + sigma * z
    return out


def cfg_combine(eps_null: np.ndarray, eps_cond: np.ndarray, w: float) -> np.ndarray:
    """Classifier-free guidance: eps_null + w (eps_cond - eps_null). w = 1 is plain conditional."""
    return eps_null + w * (eps_cond - eps_null)
