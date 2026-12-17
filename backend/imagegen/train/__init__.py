"""Track B: the trainable diffusion model (offline; not imported by the API at start-up).

diffusion_math.py  NumPy schedule + DDPM/DDIM/CFG formulas (tested without torch)
labels.py          closed-vocabulary label space shared by training and serving
dataset.py         procedural labelled shapes, exact ground truth
unet.py            conditional convolutional U-Net            (needs torch)
trainer.py         training loop, EMA, checkpoints            (needs torch)
serve.py           loads a checkpoint for DiffusionBackend    (needs torch)
selftest.py        end-to-end smoke test to run on the training machine
"""
