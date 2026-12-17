"""HTTP surface of the image studio, mounted by api.py under /studio.

    GET    /studio/capabilities      engines, sizes, styles, edit filters, plan + usage
    POST   /studio/generate          -> {job_id}; poll the job for results
    GET    /studio/jobs/{id}         status, progress, results so far
    DELETE /studio/jobs/{id}         cancel
    POST   /studio/edit              apply convolution edits to an uploaded image

All routes require a verified Supabase session. Generating needs the plan
entitlement `can_generate_images` (tiers.py); the same flag gates edits.
"""
from __future__ import annotations

import base64
import binascii
import time

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

import config
from . import edit, pngio
from .backends import BackendError
from .engine import GenRequest, ImageEngine, RequestError
from .jobs import DailyLimitReached, JobRegistry, TooManyJobs

MAX_EDIT_B64_CHARS = 14_000_000        # ~10 MB of image bytes


class GenerateBody(BaseModel):
    prompt: str = Field(..., max_length=2000)
    width: int = 512
    height: int = 512
    seed: int | None = None
    n: int = 1
    styles: list[str] = Field(default_factory=list, max_length=6)
    engine: str = "auto"
    strict: bool = False


class EditBody(BaseModel):
    image: str = Field(..., max_length=MAX_EDIT_B64_CHARS)    # data URL or bare base64
    ops: list[dict] = Field(..., max_length=edit.MAX_OPS + 4)
    format: str = "jpeg"                                       # jpeg | png


def _decode_data_url(value: str) -> bytes:
    b64 = value.split(",", 1)[1] if value.startswith("data:") and "," in value else value
    try:
        return base64.b64decode(b64, validate=False)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="That image couldn't be read.")


def build_router(*, require_user, subscriptions, enforce_limits, engine: ImageEngine | None = None) -> APIRouter:
    engine = engine or ImageEngine()
    jobs = JobRegistry(engine, config.IMAGEGEN_WORKERS, config.IMAGEGEN_JOB_TTL_S,
                       config.IMAGEGEN_MAX_ACTIVE_PER_USER, config.IMAGEGEN_DAILY_PER_USER)
    router = APIRouter(prefix="/studio", tags=["image studio"])

    def allowed(user_id: str) -> bool:
        return bool(subscriptions.entitlements_for(user_id).can_generate_images)

    def require_entitlement(user_id: str) -> None:
        if not allowed(user_id):
            raise HTTPException(status_code=403, detail="Creating and editing images is part of the Pro plan.")

    @router.get("/capabilities")
    def capabilities(user_id: str = Depends(require_user)):
        caps = engine.capabilities()
        # Users see which engines exist, never why one is off or what runs it.
        caps["engines"] = [{"id": e["id"], "label": e["label"], "reproducible": e["reproducible"]}
                           for e in caps["engines"] if e["available"]]
        return {**caps, "allowed": allowed(user_id), "tier": subscriptions.get_tier(user_id).value,
                "daily_limit": config.IMAGEGEN_DAILY_PER_USER, "used_today": jobs.daily.used(user_id)}

    @router.post("/generate")
    def generate(body: GenerateBody, request: Request, user_id: str = Depends(require_user)):
        enforce_limits(request, user_id)
        require_entitlement(user_id)
        req = GenRequest(prompt=body.prompt, width=body.width, height=body.height, seed=body.seed,
                         n=body.n, styles=body.styles, backend=body.engine, strict=body.strict)
        try:
            job = jobs.submit(user_id, req)
        except RequestError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except TooManyJobs:
            raise HTTPException(status_code=429, detail="You already have images being created. "
                                                        "Wait for them to finish, or cancel one.")
        except DailyLimitReached as e:
            raise HTTPException(status_code=429, detail=f"You've reached today's limit of {e.limit} images. "
                                                        "It resets at midnight UTC.")
        except BackendError as e:
            raise HTTPException(status_code=503, detail=str(e))
        return {"job_id": job.id}

    @router.get("/jobs/{job_id}")
    def job_status(job_id: str, user_id: str = Depends(require_user)):
        job = jobs.get(job_id, user_id)
        if not job:
            raise HTTPException(status_code=404, detail="That job has expired or doesn't exist.")
        return job.public()

    @router.delete("/jobs/{job_id}")
    def cancel_job(job_id: str, user_id: str = Depends(require_user)):
        return {"cancelled": jobs.cancel(job_id, user_id)}

    @router.post("/edit")
    def edit_image(body: EditBody, request: Request, user_id: str = Depends(require_user)):
        enforce_limits(request, user_id)
        require_entitlement(user_id)
        raw = _decode_data_url(body.image)
        try:
            img = pngio.decode_image(raw)
            if img.shape[0] * img.shape[1] > config.IMAGEGEN_EDIT_MAX_PIXELS:
                raise HTTPException(status_code=413, detail="That image is too large to edit. "
                                                            "Try one under about 1700 × 1700 pixels.")
            t0 = time.perf_counter()
            out = edit.apply_ops(img, body.ops)
        except pngio.ImageDecodeError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except edit.EditError as e:
            raise HTTPException(status_code=400, detail=str(e))
        as_png = body.format == "png"
        data = pngio.encode_png(out, {"engine": "edit", "ops": ",".join(o.get("op", "?") for o in body.ops)}) \
            if as_png else pngio.encode_jpeg(out)
        mime = "image/png" if as_png else "image/jpeg"
        return {"image": f"data:{mime};base64," + base64.b64encode(data).decode(),
                "width": int(out.shape[1]), "height": int(out.shape[0]),
                "elapsed_ms": int((time.perf_counter() - t0) * 1000)}

    router.jobs = jobs            # exposed for tests
    return router
