# imagegen: the image studio

Layers (design doc section 5), bottom to top:

| Layer | Files | Notes |
|---|---|---|
| Foundation | `conv.py`, `kernels.py` | NumPy matrix/convolution engine: tiled im2col matmul, separable filters, backward pass, pooling. Oracle for everything else. |
| Rendering | `scene.py`, `render.py` | Closed-vocabulary prompt parser; SDF shapes, Gaussian shadows/glow, matrix-product noise. Deterministic in (prompt, size, seed). |
| Edit | `edit.py` | 13 whitelisted filters (convolutions + colour matrices), bounded and clamped. |
| Engines | `backends.py`, `engine.py` | `shapes` (always on), `hosted` and `diffusion` (optional, report availability). `auto` tries `IMAGEGEN_BACKEND_ORDER`, falling through on failure. |
| Service | `jobs.py`, `routes.py` | Async jobs, per-user concurrency + daily caps, tier gating, `/studio/*`. |
| Training (offline) | `train/` | PyTorch conditional U-Net + DDPM/DDIM/CFG. See `train/README.md`. |

Conventions: "convolution" here is cross-correlation (kernel not flipped), as in
every deep-learning library; `conv.convolve2d` is the true flipped form.
Every PNG carries `zorah:model`, `zorah:seed`, `zorah:prompt` text chunks.

Limits to know about: job state and the daily counter are in memory (fine for
one instance; move to a shared store before scaling out). The `shapes` engine
understands shapes, colours, sizes, counts, positions, backgrounds and styles
only; the UI shows which words were ignored.

Tests: `pytest tests/test_imagegen_*.py` (from `backend/`).
