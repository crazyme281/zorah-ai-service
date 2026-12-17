"""Track B maths, labels and dataset (no torch needed) + torch smoke tests (skipped without it)."""
import numpy as np
import pytest

from imagegen.scene import parse_prompt
from imagegen.train import dataset, diffusion_math as dm, labels


def test_linear_schedule_matches_ddpm_setting():
    s = dm.make_schedule(1000, "linear")
    assert s.betas[0] == pytest.approx(1e-4) and s.betas[-1] == pytest.approx(0.02)
    assert np.all(np.diff(s.alpha_bars) < 0) and 1e-5 < s.alpha_bars[-1] < 1e-4   # ~pure noise at T


def test_cosine_schedule_is_valid():
    s = dm.make_schedule(1000, "cosine")
    assert np.all(s.betas > 0) and s.betas.max() <= 0.999 and np.all(np.diff(s.alpha_bars) < 0)
    with pytest.raises(ValueError):
        dm.make_schedule(10, "nope")


def test_forward_process_is_variance_preserving():
    rng = np.random.default_rng(0)
    s = dm.make_schedule()
    x0, eps = rng.standard_normal(400_000), rng.standard_normal(400_000)
    for t in (10, 300, 999):
        xt = dm.q_sample(x0, t, eps, s)
        assert abs(xt.var() - 1.0) < 0.02
        assert abs(np.var(xt - np.sqrt(s.alpha_bars[t]) * x0) - (1 - s.alpha_bars[t])) < 0.02


def test_ddpm_step_equals_true_posterior_mean():
    rng = np.random.default_rng(1)
    s = dm.make_schedule(200)
    x0, eps = rng.standard_normal((2, 3, 4, 4)), rng.standard_normal((2, 3, 4, 4))
    for t in (1, 50, 199):
        xt = dm.q_sample(x0, t, eps, s)
        oracle_eps = (xt - np.sqrt(s.alpha_bars[t]) * x0) / np.sqrt(1 - s.alpha_bars[t])
        mean = dm.ddpm_step(xt, t, oracle_eps, s, noise=np.zeros_like(xt))
        c0, ct = dm.posterior_mean_coefs(t, s)
        assert np.allclose(mean, c0 * x0 + ct * xt, atol=1e-9)


@pytest.mark.parametrize("steps", [1000, 50, 10])
def test_ddim_with_oracle_noise_recovers_x0_exactly(steps):
    rng = np.random.default_rng(2)
    s = dm.make_schedule(1000)
    x0 = rng.uniform(-1, 1, (1, 3, 8, 8))
    ts = dm.ddim_timesteps(1000, steps)
    x = dm.q_sample(x0, int(ts[0]), rng.standard_normal(x0.shape), s)
    for i, t in enumerate(ts):
        eps = (x - np.sqrt(s.alpha_bars[t]) * x0) / np.sqrt(1 - s.alpha_bars[t])
        x = dm.ddim_step(x, int(t), int(ts[i + 1]) if i + 1 < len(ts) else -1, eps, s)
    assert np.allclose(x, x0, atol=1e-9)


def test_ddim_timesteps_and_cfg():
    ts = dm.ddim_timesteps(1000, 50)
    assert ts[0] == 999 and ts[-1] == 0 and np.all(np.diff(ts) < 0)
    a, b = np.array([1.0, 2.0]), np.array([3.0, 6.0])
    assert np.array_equal(dm.cfg_combine(a, b, 1.0), b) and np.array_equal(dm.cfg_combine(a, b, 0.0), a)
    assert np.array_equal(dm.cfg_combine(a, b, 2.0), [5.0, 10.0])


def test_labels_roundtrip_and_scope():
    for lab in range(labels.N_CLASSES):
        assert labels.encode(*labels.decode(lab)) == lab
    assert labels.scene_to_label(parse_prompt("a red circle")) == labels.encode("circle", "red")
    assert labels.scene_to_label(parse_prompt("a red circle and a blue star")) is None   # one object only
    assert labels.scene_to_label(parse_prompt("a gold ring")) is None                    # not in label space
    assert labels.scene_to_label(parse_prompt("abstract waves")) is None


def test_dataset_is_deterministic_with_exact_labels():
    for lab in range(labels.N_CLASSES):
        a, b = dataset.render_sample(lab, 32, 7), dataset.render_sample(lab, 32, 7)
        assert np.array_equal(a, b)
        _, colour = labels.decode(lab)
        # the object always covers the centre pixel and is drawn flat, so it is exactly the class colour
        assert np.abs(a[16, 16].astype(int) - np.array(labels.color_rgb(colour))).max() <= 1, lab
    x, y = dataset.ShapesDataset(100, 32, 0)[5]
    assert x.shape == (3, 32, 32) and x.dtype == np.float32 and -1 <= x.min() and x.max() <= 1 and y == 5


def test_torch_selftest():
    pytest.importorskip("torch")
    from imagegen.train import selftest
    selftest.main()
