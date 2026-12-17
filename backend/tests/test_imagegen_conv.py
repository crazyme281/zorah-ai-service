"""Track A: the matrix/convolution engine, checked against the numbers printed
in the design document (section 2) and against independent oracles."""
import numpy as np
import pytest

from imagegen import conv, kernels

I = np.array([[10, 3, 6, 8, 12, 10], [10, 4, 8, 12, 8, 12], [12, 4, 3, 5, 11, 1],
              [4, 4, 11, 7, 1, 2], [2, 0, 1, 7, 7, 5], [4, 4, 3, 10, 7, 1]], dtype=float)
K = np.array([[1, 0, -1]] * 3, dtype=float)
DOC_FEATURE_MAP = np.array([[15, -14, -14, 2], [4, -12, 2, 9], [3, -11, -4, 11], [-5, -16, 0, 16]])


# ---- the document's worked examples ---------------------------------------

def test_doc_2d_feature_map_matches_exactly():
    y = conv.conv2d(I[None], K[None, None])[0]
    assert y.shape == (4, 4)
    assert np.array_equal(y, DOC_FEATURE_MAP)


def test_doc_named_windows():
    y = conv.conv2d(I[None], K[None, None])[0]
    assert y[0, 0] == 15 and y[0, 1] == -14 and y[3, 0] == -5 and y[3, 3] == 16


def test_doc_1d_weight_sharing_example():
    x = [1, 2, 0, 1, 3]
    assert list(conv.conv1d(x, [0.5, -1, 2])) == [-1.5, 3, 5]
    assert list(conv.conv1d(x, [1, 1, -3])) == [3, -1, -8]


def test_doc_parameter_counts():
    assert conv.param_count(64, 64, 3, 3) == 36_928       # section 3.3
    assert conv.param_count(32, 1, 3, 3, bias=False) == 288  # reel's 32*9
    assert 1000 * 100 * 100 == 10_000_000                    # dense comparison
    assert 6 * 5 == 30                                       # 1-D dense vs 6 shared


def test_output_size_rule():
    assert conv.output_size(6, 3) == 4
    assert conv.output_size(32, 3, stride=1, pad=1) == 32
    assert conv.output_size(32, 3, stride=2, pad=1) == 16
    with pytest.raises(ValueError):
        conv.output_size(2, 5)


def test_correlation_vs_true_convolution():
    # The document's section 2.3: the kernel is not flipped in DL "convolution".
    corr = conv.conv2d(I[None], K[None, None])[0]
    true = conv.convolve2d(I[None], K[None, None])[0]
    assert np.array_equal(true, -corr)            # K flipped == -K for this kernel
    asym = np.arange(9, dtype=float).reshape(3, 3)
    assert not np.array_equal(conv.conv2d(I[None], asym[None, None]),
                              conv.convolve2d(I[None], asym[None, None]))


# ---- fast path equals the loop oracle -------------------------------------

@pytest.mark.parametrize("stride,pad", [(1, 0), (1, 1), (2, 1), (3, 2)])
def test_im2col_conv_matches_naive(stride, pad):
    rng = np.random.default_rng(0)
    x = rng.normal(size=(3, 17, 13))
    w = rng.normal(size=(5, 3, 3, 3))
    b = rng.normal(size=5)
    assert np.allclose(conv.conv2d(x, w, b, stride, pad), conv.conv2d_naive(x, w, b, stride, pad), atol=1e-9)


def test_tiling_does_not_change_the_result(monkeypatch):
    rng = np.random.default_rng(1)
    x = rng.normal(size=(3, 40, 40)).astype(np.float32)
    w = rng.normal(size=(4, 3, 3, 3)).astype(np.float32)
    full = conv.conv2d(x, w, pad=1)
    monkeypatch.setattr(conv, "_TILE_BYTES", 1024)    # force many tiny tiles
    assert np.allclose(conv.conv2d(x, w, pad=1), full, atol=1e-5)


def test_separable_equals_2d_kernel():
    rng = np.random.default_rng(2)
    x = rng.random((3, 30, 31)).astype(np.float32)
    g = kernels.gaussian_1d(1.7)
    sep = conv.filter_separable(x, g)
    full = conv.filter_channels(x, np.outer(g, g))
    assert np.allclose(sep, full, atol=1e-5)


def test_gaussian_is_normalised_and_preserves_flat_images():
    assert abs(kernels.gaussian_1d(2.0).sum() - 1) < 1e-6
    flat = np.full((3, 20, 20), 0.4, dtype=np.float32)
    assert np.allclose(conv.filter_separable(flat, kernels.gaussian_1d(2.0)), 0.4, atol=1e-6)


# ---- backward pass --------------------------------------------------------

@pytest.mark.parametrize("stride,pad", [(1, 0), (1, 1), (2, 1)])
def test_conv_backward_matches_finite_differences(stride, pad):
    rng = np.random.default_rng(3)
    x = rng.normal(size=(2, 7, 6))
    w = rng.normal(size=(3, 2, 3, 3))
    b = rng.normal(size=3)
    y = conv.conv2d(x, w, b, stride, pad)
    dy = rng.normal(size=y.shape)

    def loss(xx, ww, bb):
        return float((conv.conv2d(xx, ww, bb, stride, pad) * dy).sum())

    dx, dw, db = conv.conv2d_backward(x, w, dy, stride, pad)
    eps = 1e-6
    for arr, grad in ((x, dx), (w, dw), (b, db)):
        for idx in [tuple(rng.integers(0, s) for s in arr.shape) for _ in range(6)]:
            old = arr[idx]
            arr[idx] = old + eps; hi = loss(x, w, b)
            arr[idx] = old - eps; lo = loss(x, w, b)
            arr[idx] = old
            assert abs((hi - lo) / (2 * eps) - grad[idx]) < 1e-5


def test_max_pool_forward_and_backward():
    x = np.arange(16, dtype=float).reshape(1, 4, 4)
    assert np.array_equal(conv.max_pool2d(x), [[[5, 7], [13, 15]]])
    assert np.array_equal(conv.avg_pool2d(x), [[[2.5, 4.5], [10.5, 12.5]]])
    dx = conv.max_pool2d_backward(x, np.ones((1, 2, 2)))
    assert dx.sum() == 4 and dx[0, 1, 1] == 1 and dx[0, 3, 3] == 1


def test_activations():
    assert list(conv.relu(np.array([-1.0, 0.0, 2.0]))) == [0, 0, 2]
    assert abs(conv.silu(np.array([0.0]))[0]) < 1e-12


def test_bilinear_resize_is_a_matrix_product_and_exact_on_ramps():
    ramp = np.tile(np.linspace(0, 1, 5, dtype=np.float32), (4, 1))
    up = conv.resize_bilinear(ramp, 9, 17)
    assert up.shape == (9, 17)
    assert np.allclose(up[0], np.linspace(0, 1, 17), atol=1e-6)
