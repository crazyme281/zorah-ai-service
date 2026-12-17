"""Named convolution kernels used by the edit filters and the renderer."""
from __future__ import annotations

import numpy as np


def gaussian_1d(sigma: float, radius: int | None = None) -> np.ndarray:
    """Normalised 1-D Gaussian. radius defaults to ceil(3*sigma)."""
    sigma = max(float(sigma), 1e-3)
    r = radius if radius is not None else max(1, int(np.ceil(3 * sigma)))
    t = np.arange(-r, r + 1, dtype=np.float32)
    k = np.exp(-(t * t) / (2 * sigma * sigma))
    return (k / k.sum()).astype(np.float32)


def gaussian_2d(sigma: float, radius: int | None = None) -> np.ndarray:
    g = gaussian_1d(sigma, radius)
    return np.outer(g, g).astype(np.float32)


def box_1d(size: int) -> np.ndarray:
    return np.full(size, 1.0 / size, dtype=np.float32)


SHARPEN = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]], dtype=np.float32)
LAPLACIAN = np.array([[0, 1, 0], [1, -4, 1], [0, 1, 0]], dtype=np.float32)
SOBEL_X = np.array([[1, 0, -1], [2, 0, -2], [1, 0, -1]], dtype=np.float32)
SOBEL_Y = SOBEL_X.T.copy()
PREWITT_X = np.array([[1, 0, -1]] * 3, dtype=np.float32)   # the vertical-edge detector from the design doc
EMBOSS = np.array([[-2, -1, 0], [-1, 1, 1], [0, 1, 2]], dtype=np.float32)

KERNELS = {
    "sharpen": SHARPEN, "laplacian": LAPLACIAN, "sobel_x": SOBEL_X,
    "sobel_y": SOBEL_Y, "prewitt_x": PREWITT_X, "emboss": EMBOSS,
}
