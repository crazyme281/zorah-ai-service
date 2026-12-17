"""
Matrix and convolution engine (Track A of the image-generation design).

Everything here is plain NumPy. It does three jobs:

1. It is the reference implementation of the operations in the design
   document (conv2d, pooling, ReLU/SiLU, im2col, backward pass), and the
   oracle the PyTorch model is tested against.
2. It is the engine the production renderer and the image-edit filters run
   on, so it is written to be fast and memory-bounded, not just clear:
     - convolution is a matrix product over im2col windows (cols @ W.T);
     - im2col is processed in row tiles so a large image never builds a
       multi-hundred-MB window matrix (important on a 512 MB host);
     - filters that factor into two 1-D passes (Gaussian, box) use
       filter_separable(), which costs O(k) per pixel instead of O(k^2).
3. It documents one terminology point once: what deep-learning libraries
   (and this module) call "convolution" is cross-correlation - the kernel
   slides without being flipped. True convolution is convolve2d().

Shapes: images are (C, H, W); conv weights are (C_out, C_in, kh, kw).
"""
from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

# Upper bound on the im2col window matrix built at once (bytes). The matrix
# product is computed tile by tile so peak memory stays near this value.
_TILE_BYTES = 24 * 1024 * 1024


# --------------------------------------------------------------------------
# Size / parameter arithmetic (design doc section 3.3)
# --------------------------------------------------------------------------

def output_size(n: int, k: int, stride: int = 1, pad: int = 0) -> int:
    """floor((n + 2*pad - k) / stride) + 1"""
    if k > n + 2 * pad:
        raise ValueError(f"kernel {k} larger than padded input {n + 2 * pad}")
    return (n + 2 * pad - k) // stride + 1


def param_count(c_out: int, c_in: int, kh: int, kw: int, bias: bool = True) -> int:
    """c_out*c_in*kh*kw (+ c_out). Independent of image size - the point of
    weight sharing."""
    return c_out * c_in * kh * kw + (c_out if bias else 0)


# --------------------------------------------------------------------------
# Padding and im2col
# --------------------------------------------------------------------------

def pad_image(x: np.ndarray, pad: int, mode: str = "constant") -> np.ndarray:
    """Pad the two spatial axes of a (C, H, W) array. mode: constant|edge|reflect."""
    if not pad:
        return x
    return np.pad(x, ((0, 0), (pad, pad), (pad, pad)), mode=mode)


def im2col(x: np.ndarray, kh: int, kw: int, stride: int = 1, pad: int = 0,
           pad_mode: str = "constant") -> np.ndarray:
    """Unfold every kh x kw window into a row.

    (C, H, W) -> (H_out*W_out, C*kh*kw). The column order is (c, m, n), which
    matches w.reshape(C_out, -1), so convolution becomes cols @ W.T.
    """
    xp = pad_image(x, pad, pad_mode)
    win = sliding_window_view(xp, (kh, kw), axis=(1, 2))[:, ::stride, ::stride]
    c, ho, wo = win.shape[:3]
    return win.transpose(1, 2, 0, 3, 4).reshape(ho * wo, c * kh * kw)


def col2im(cols: np.ndarray, x_shape: tuple, kh: int, kw: int, stride: int = 1,
           pad: int = 0) -> np.ndarray:
    """Inverse accumulation of im2col (sums overlapping windows). Used by the
    backward pass: shared weights mean overlapping contributions add up."""
    c, h, w = x_shape
    ho = output_size(h, kh, stride, pad)
    wo = output_size(w, kw, stride, pad)
    dxp = np.zeros((c, h + 2 * pad, w + 2 * pad), dtype=cols.dtype)
    blocks = cols.reshape(ho, wo, c, kh, kw)
    for m in range(kh):
        for n in range(kw):
            dxp[:, m:m + stride * ho:stride, n:n + stride * wo:stride] += \
                blocks[:, :, :, m, n].transpose(2, 0, 1)
    return dxp[:, pad:pad + h, pad:pad + w] if pad else dxp


# --------------------------------------------------------------------------
# Convolution (cross-correlation)
# --------------------------------------------------------------------------

def conv2d(x: np.ndarray, w: np.ndarray, b: np.ndarray | None = None, stride: int = 1,
           pad: int = 0, pad_mode: str = "constant") -> np.ndarray:
    """Multi-channel 2-D cross-correlation.

        Y[o,i,j] = b[o] + sum_{c,m,n} X[c, i*s+m, j*s+n] * W[o,c,m,n]

    Implemented as a tiled matrix product over im2col windows.
    """
    c_out, c_in, kh, kw = w.shape
    if x.shape[0] != c_in:
        raise ValueError(f"input has {x.shape[0]} channels, weights expect {c_in}")
    xp = pad_image(x, pad, pad_mode)
    ho = output_size(xp.shape[1], kh, stride)
    wo = output_size(xp.shape[2], kw, stride)
    wmat = w.reshape(c_out, -1).T                       # (K, C_out)
    win = sliding_window_view(xp, (kh, kw), axis=(1, 2))[:, ::stride, ::stride]

    out = np.empty((ho, wo, c_out), dtype=np.result_type(x, w, np.float32))
    k = c_in * kh * kw
    rows = max(1, _TILE_BYTES // max(1, wo * k * x.dtype.itemsize))
    for r0 in range(0, ho, rows):
        r1 = min(ho, r0 + rows)
        tile = win[:, r0:r1].transpose(1, 2, 0, 3, 4).reshape((r1 - r0) * wo, k)
        out[r0:r1] = (tile @ wmat).reshape(r1 - r0, wo, c_out)
    y = out.transpose(2, 0, 1)
    if b is not None:
        y = y + b[:, None, None]
    return np.ascontiguousarray(y)


def conv2d_naive(x: np.ndarray, w: np.ndarray, b: np.ndarray | None = None,
                 stride: int = 1, pad: int = 0) -> np.ndarray:
    """The loop form from the design document. Slow; exists as the oracle
    that conv2d() is tested against."""
    if pad:
        x = pad_image(x, pad)
    c_out, _, kh, kw = w.shape
    _, h, wd = x.shape
    ho = (h - kh) // stride + 1
    wo = (wd - kw) // stride + 1
    y = np.zeros((c_out, ho, wo), dtype=np.result_type(x, w))
    for i in range(ho):
        for j in range(wo):
            patch = x[:, i * stride:i * stride + kh, j * stride:j * stride + kw]
            y[:, i, j] = np.tensordot(w, patch, axes=([1, 2, 3], [0, 1, 2]))
    if b is not None:
        y += b[:, None, None]
    return y


def flip_kernel(w: np.ndarray) -> np.ndarray:
    """Rotate the spatial axes 180 degrees."""
    return w[..., ::-1, ::-1]


def convolve2d(x: np.ndarray, w: np.ndarray, *args, **kwargs) -> np.ndarray:
    """True mathematical convolution = cross-correlation with a flipped kernel."""
    return conv2d(x, flip_kernel(w), *args, **kwargs)


def conv1d(x: np.ndarray, w: np.ndarray, b: float = 0.0) -> np.ndarray:
    """1-D cross-correlation, a_i = sum_k w[k]*x[i+k] + b (the weight-sharing
    example in the design document)."""
    k = len(w)
    return sliding_window_view(np.asarray(x, dtype=float), k) @ np.asarray(w, dtype=float) + b


def conv2d_backward(x: np.ndarray, w: np.ndarray, dy: np.ndarray, stride: int = 1,
                    pad: int = 0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Gradients of conv2d (zero padding) given dL/dy. Returns (dx, dw, db).

    dw is the correlation of the input windows with dy; dx is the full
    convolution of dy with the flipped kernel (computed here as W.T @ dy
    followed by col2im). Gradients from every position add into the same
    kernel entries - that is what weight sharing means for backprop.
    """
    c_out, c_in, kh, kw = w.shape
    cols = im2col(x, kh, kw, stride, pad)               # (P, K)
    dy2 = dy.reshape(c_out, -1)                         # (C_out, P)
    dw = (dy2 @ cols).reshape(w.shape)
    db = dy2.sum(axis=1)
    dcols = dy2.T @ w.reshape(c_out, -1)                # (P, K)
    dx = col2im(dcols, x.shape, kh, kw, stride, pad)
    return dx, dw, db


# --------------------------------------------------------------------------
# Separable / per-channel filtering (what the renderer and edits use)
# --------------------------------------------------------------------------

def _correlate_axis(xp: np.ndarray, k: np.ndarray, axis: int) -> np.ndarray:
    """Valid 1-D correlation along `axis` by accumulating shifted slices.

    This deliberately avoids sliding_window_view + tensordot: tensordot copies
    the window view, which for a 1568x1568 RGB image and a 61-tap kernel is
    ~1.9 GB. Here the working set is two output-sized buffers, whatever the
    kernel size.
    """
    n = xp.shape[axis] - len(k) + 1
    out_shape = list(xp.shape)
    out_shape[axis] = n
    out = np.zeros(out_shape, dtype=xp.dtype)
    tmp = np.empty(out_shape, dtype=xp.dtype)
    for i, kv in enumerate(k):
        if kv == 0:
            continue
        sl = [slice(None)] * xp.ndim
        sl[axis] = slice(i, i + n)
        np.multiply(xp[tuple(sl)], kv, out=tmp)
        out += tmp
    return out


def filter_separable(x: np.ndarray, k1d: np.ndarray, pad_mode: str = "reflect") -> np.ndarray:
    """Apply a 1-D kernel along W, then along H, to every channel of (C,H,W).

    Equivalent to correlating with the outer product of k1d with itself, at
    O(k) instead of O(k^2) work per pixel, and with memory proportional to the
    image (not to image x kernel).
    """
    x = np.asarray(x, dtype=np.float32) if not np.issubdtype(np.asarray(x).dtype, np.floating) else x
    k1d = np.asarray(k1d, dtype=x.dtype)
    r = len(k1d) // 2
    xp = np.pad(x, ((0, 0), (r, r), (r, r)), mode=pad_mode) if r else x
    return _correlate_axis(_correlate_axis(xp, k1d, axis=2), k1d, axis=1)


def filter_channels(x: np.ndarray, k2d: np.ndarray, pad_mode: str = "reflect") -> np.ndarray:
    """Apply one 2-D kernel to each channel independently (depthwise), by
    accumulating shifted slices (zero taps skipped)."""
    kh, kw = k2d.shape
    ph, pw = kh // 2, kw // 2
    xp = np.pad(x, ((0, 0), (ph, ph), (pw, pw)), mode=pad_mode)
    _, h, w = x.shape
    out = np.zeros(x.shape, dtype=xp.dtype)
    tmp = np.empty(x.shape, dtype=xp.dtype)
    for m in range(kh):
        for n in range(kw):
            kv = k2d[m, n]
            if kv == 0:
                continue
            np.multiply(xp[:, m:m + h, n:n + w], kv, out=tmp)
            out += tmp
    return out


# --------------------------------------------------------------------------
# Nonlinearities and pooling
# --------------------------------------------------------------------------

def relu(x: np.ndarray) -> np.ndarray:
    return np.maximum(0, x)


def silu(x: np.ndarray) -> np.ndarray:
    """x * sigmoid(x); the activation diffusion U-Nets normally use."""
    return x / (1.0 + np.exp(-x))


def _pool_windows(x: np.ndarray, k: int, stride: int) -> np.ndarray:
    return sliding_window_view(x, (k, k), axis=(1, 2))[:, ::stride, ::stride]


def max_pool2d(x: np.ndarray, k: int = 2, stride: int | None = None) -> np.ndarray:
    return _pool_windows(x, k, stride or k).max(axis=(3, 4))


def avg_pool2d(x: np.ndarray, k: int = 2, stride: int | None = None) -> np.ndarray:
    return _pool_windows(x, k, stride or k).mean(axis=(3, 4))


def max_pool2d_backward(x: np.ndarray, dy: np.ndarray, k: int = 2,
                        stride: int | None = None) -> np.ndarray:
    """Route each output gradient to the (first) arg-max input of its window."""
    s = stride or k
    c, ho, wo = dy.shape
    win = _pool_windows(x, k, s)
    idx = win.reshape(c, ho, wo, k * k).argmax(axis=-1)
    m, n = np.divmod(idx, k)
    cc, ii, jj = np.meshgrid(np.arange(c), np.arange(ho), np.arange(wo), indexing="ij")
    dx = np.zeros_like(x)
    np.add.at(dx, (cc, ii * s + m, jj * s + n), dy)
    return dx


# --------------------------------------------------------------------------
# Resampling as matrix multiplication
# --------------------------------------------------------------------------

def bilinear_matrix(n_out: int, n_in: int) -> np.ndarray:
    """(n_out, n_in) matrix that linearly resamples a length-n_in signal to
    length n_out (align-corners). Resizing an image is then U_h @ X @ U_w.T -
    the matrix-operations view of upsampling used by the noise generator."""
    if n_in == 1:
        return np.ones((n_out, 1), dtype=np.float32)
    pos = np.linspace(0, n_in - 1, n_out)
    lo = np.clip(np.floor(pos).astype(int), 0, n_in - 2)
    frac = (pos - lo).astype(np.float32)
    m = np.zeros((n_out, n_in), dtype=np.float32)
    rows = np.arange(n_out)
    m[rows, lo] = 1.0 - frac
    m[rows, lo + 1] = frac
    return m


def resize_bilinear(x2d: np.ndarray, h: int, w: int) -> np.ndarray:
    """Bilinear resize of a 2-D array via two matrix products."""
    return bilinear_matrix(h, x2d.shape[0]) @ x2d @ bilinear_matrix(w, x2d.shape[1]).T
