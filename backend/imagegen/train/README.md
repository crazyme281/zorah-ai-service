# Track B: training the diffusion engine

Not needed to run the app. The app works today with the NumPy "Zorah Shapes"
engine; this folder is how you replace it with a learned model (design doc
stages 4-5) when you have a GPU.

    pip install -r requirements-train.txt     # from backend/imagegen/train
    cd backend
    python -m imagegen.train.selftest         # run this first (about a minute on CPU)
    python -m imagegen.train.trainer --steps 20000 --name shapes32

Checkpoints land in `backend/checkpoints/` and are never overwritten. To serve
one, run the API on a machine with torch and set
`IMAGEGEN_DIFFUSION_CKPT=checkpoints/shapes32-s20000.pt`. The engine then
appears automatically and (with the default `IMAGEGEN_BACKEND_ORDER`) is tried
first. It only draws one coloured shape from the label space in `labels.py`;
any other prompt falls through to the next engine.

Status: the maths (`diffusion_math.py`), labels and dataset are unit-tested.
The torch files were written to the design document but had not been executed
when this was delivered - `selftest.py` is the first thing to run.
