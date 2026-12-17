"""Conditional convolutional U-Net (design doc 6.2). Requires torch.

32x32 default: base 64 channels, multipliers (1, 2, 2), two residual blocks per
level, strided-conv downsampling, nearest-neighbour upsampling + 3x3 conv,
self-attention only at the 8x8 level, GroupNorm + SiLU, skip connections
concatenated in the decoder. Time and class embeddings are summed and injected
into every residual block. Class index N_CLASSES is the "no condition" token used
for classifier-free guidance.

The convolution blocks ARE the feature extractor - there is deliberately no
separate CNN stage in front of the U-Net (document section 4).
"""
from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F


def timestep_embedding(t: torch.Tensor, dim: int) -> torch.Tensor:
    half = dim // 2
    freqs = torch.exp(-math.log(10_000.0) * torch.arange(half, device=t.device, dtype=torch.float32) / half)
    args = t.float()[:, None] * freqs[None]
    return torch.cat([args.sin(), args.cos()], dim=1)


class ResBlock(nn.Module):
    def __init__(self, cin: int, cout: int, emb_dim: int, groups: int = 8, dropout: float = 0.0):
        super().__init__()
        self.norm1, self.conv1 = nn.GroupNorm(groups, cin), nn.Conv2d(cin, cout, 3, padding=1)
        self.emb = nn.Linear(emb_dim, cout)
        self.norm2, self.conv2 = nn.GroupNorm(groups, cout), nn.Conv2d(cout, cout, 3, padding=1)
        self.drop = nn.Dropout(dropout)
        self.skip = nn.Conv2d(cin, cout, 1) if cin != cout else nn.Identity()

    def forward(self, x, emb):
        h = self.conv1(F.silu(self.norm1(x)))
        h = h + self.emb(F.silu(emb))[:, :, None, None]
        h = self.conv2(self.drop(F.silu(self.norm2(h))))
        return h + self.skip(x)


class Attention(nn.Module):
    def __init__(self, c: int, groups: int = 8, heads: int = 4):
        super().__init__()
        self.heads = heads
        self.norm = nn.GroupNorm(groups, c)
        self.qkv = nn.Conv2d(c, 3 * c, 1)
        self.proj = nn.Conv2d(c, c, 1)

    def forward(self, x):
        b, c, h, w = x.shape
        q, k, v = self.qkv(self.norm(x)).reshape(b, 3, self.heads, c // self.heads, h * w).unbind(1)
        out = F.scaled_dot_product_attention(q.transpose(-1, -2), k.transpose(-1, -2), v.transpose(-1, -2))
        return x + self.proj(out.transpose(-1, -2).reshape(b, c, h, w))


class Downsample(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.conv = nn.Conv2d(c, c, 3, stride=2, padding=1)

    def forward(self, x):
        return self.conv(x)


class Upsample(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.conv = nn.Conv2d(c, c, 3, padding=1)

    def forward(self, x):
        return self.conv(F.interpolate(x, scale_factor=2, mode="nearest"))


def _run(blocks, h, emb):
    for b in blocks:
        h = b(h, emb) if isinstance(b, ResBlock) else b(h)
    return h


class UNet(nn.Module):
    def __init__(self, in_ch=3, base=64, mults=(1, 2, 2), n_res=2, attn_levels=(2,),
                 n_classes=36, groups=8, dropout=0.0):
        super().__init__()
        emb_dim = base * 4
        self.base, self.null_class = base, n_classes
        self.time_mlp = nn.Sequential(nn.Linear(base, emb_dim), nn.SiLU(), nn.Linear(emb_dim, emb_dim))
        self.class_emb = nn.Embedding(n_classes + 1, emb_dim)
        self.in_conv = nn.Conv2d(in_ch, base, 3, padding=1)

        self.down, chans, ch = nn.ModuleList(), [base], base
        for lvl, m in enumerate(mults):
            for _ in range(n_res):
                blocks = [ResBlock(ch, base * m, emb_dim, groups, dropout)]
                ch = base * m
                if lvl in attn_levels:
                    blocks.append(Attention(ch, groups))
                self.down.append(nn.ModuleList(blocks))
                chans.append(ch)
            if lvl != len(mults) - 1:
                self.down.append(Downsample(ch))
                chans.append(ch)

        self.mid = nn.ModuleList([ResBlock(ch, ch, emb_dim, groups), Attention(ch, groups),
                                  ResBlock(ch, ch, emb_dim, groups)])

        self.up = nn.ModuleList()
        for lvl, m in reversed(list(enumerate(mults))):
            for i in range(n_res + 1):
                blocks = [ResBlock(ch + chans.pop(), base * m, emb_dim, groups, dropout)]
                ch = base * m
                if lvl in attn_levels:
                    blocks.append(Attention(ch, groups))
                if lvl != 0 and i == n_res:
                    blocks.append(Upsample(ch))
                self.up.append(nn.ModuleList(blocks))
        self.out = nn.Sequential(nn.GroupNorm(groups, ch), nn.SiLU(), nn.Conv2d(ch, in_ch, 3, padding=1))

    def forward(self, x, t, y):
        emb = self.time_mlp(timestep_embedding(t, self.base)) + self.class_emb(y)
        h = self.in_conv(x)
        hs = [h]
        for layer in self.down:
            h = layer(h) if isinstance(layer, Downsample) else _run(layer, h, emb)
            hs.append(h)
        h = _run(self.mid, h, emb)
        for blocks in self.up:
            h = _run(blocks, torch.cat([h, hs.pop()], dim=1), emb)
        return self.out(h)


def param_count(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters())
