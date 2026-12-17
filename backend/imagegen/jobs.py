"""In-process job registry for image generation.

Generation takes from tens of milliseconds to minutes depending on the engine,
so the API returns a job id immediately and the client polls. State lives in
memory: that is correct for one Render instance (jobs are short-lived and a
lost job is simply re-submitted), and it must move to a shared store (Redis /
Supabase) before running more than one instance.
"""
from __future__ import annotations

import base64
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from .backends import BackendError
from .engine import GenImage, GenRequest, ImageEngine, RequestError

log = logging.getLogger("imagegen")


class TooManyJobs(Exception):
    pass


class DailyLimitReached(Exception):
    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(f"daily image limit of {limit} reached")


class DailyCounter:
    """Images generated per user per UTC day (in memory; see module docstring)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str], int] = {}

    def used(self, user_id: str) -> int:
        with self._lock:
            return self._counts.get((user_id, date.today().isoformat()), 0)

    def take(self, user_id: str, n: int, limit: int) -> None:
        key = (user_id, date.today().isoformat())
        with self._lock:
            self._counts = {k: v for k, v in self._counts.items() if k[1] == key[1]}
            if limit and self._counts.get(key, 0) + n > limit:
                raise DailyLimitReached(limit)
            self._counts[key] = self._counts.get(key, 0) + n

    def give_back(self, user_id: str, n: int) -> None:
        key = (user_id, date.today().isoformat())
        with self._lock:
            if key in self._counts:
                self._counts[key] = max(0, self._counts[key] - n)


def _image_payload(img: GenImage) -> dict:
    return {
        "image": "data:image/png;base64," + base64.b64encode(img.png).decode(),
        "seed": img.seed, "width": img.width, "height": img.height,
        "engine": img.engine, "engine_label": img.engine_label,
        "model_version": img.model_version, "reproducible": img.reproducible,
        "scene": _public_scene(img.scene), "elapsed_ms": img.elapsed_ms,
    }


def _public_scene(scene: dict | None) -> dict | None:
    """What the UI needs to show 'how I read your prompt' - not the full scene."""
    if scene is None:
        return None
    return {"understood": scene.get("understood", []), "ignored": scene.get("ignored", []),
            "notes": scene.get("notes", []), "mode": scene.get("mode", "shapes")}


class Job:
    def __init__(self, user_id: str, req: GenRequest):
        self.id = uuid.uuid4().hex
        self.user_id = user_id
        self.req = req
        self.status = "queued"           # queued | running | done | failed | cancelled
        self.done = 0
        self.results: list[dict] = []
        self.error: str | None = None
        self.created = time.time()
        self.cancel_flag = threading.Event()

    def public(self) -> dict:
        return {"id": self.id, "status": self.status, "progress": {"done": self.done, "total": self.req.n},
                "results": list(self.results), "error": self.error}


class JobRegistry:
    def __init__(self, engine: ImageEngine, workers: int, ttl_s: int, max_active_per_user: int,
                 daily_limit: int):
        self.engine = engine
        self.ttl_s = ttl_s
        self.max_active = max_active_per_user
        self.daily_limit = daily_limit
        self.daily = DailyCounter()
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="imagegen")

    def active_for(self, user_id: str) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values()
                       if j.user_id == user_id and j.status in ("queued", "running"))

    def submit(self, user_id: str, req: GenRequest) -> Job:
        self._purge()
        # Validate up front so a bad request is a 400, not a failed job.
        from .engine import validate
        validate(req)
        self.engine.resolve_backends(req.backend)     # unavailable engine -> 400/503 now, not a failed job later
        with self._lock:
            active = sum(1 for j in self._jobs.values()
                         if j.user_id == user_id and j.status in ("queued", "running"))
            if active >= self.max_active:
                raise TooManyJobs()
        self.daily.take(user_id, req.n, self.daily_limit)
        job = Job(user_id, req)
        with self._lock:
            self._jobs[job.id] = job
        self._pool.submit(self._run, job)
        return job

    def get(self, job_id: str, user_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
        return job if job and job.user_id == user_id else None

    def cancel(self, job_id: str, user_id: str) -> bool:
        job = self.get(job_id, user_id)
        if not job or job.status not in ("queued", "running"):
            return False
        job.cancel_flag.set()
        return True

    def _run(self, job: Job) -> None:
        if job.cancel_flag.is_set():
            job.status = "cancelled"
            self.daily.give_back(job.user_id, job.req.n)
            return
        job.status = "running"
        try:
            self.engine.generate(
                job.req,
                on_progress=lambda done, total: setattr(job, "done", done),
                cancelled=job.cancel_flag.is_set,
                on_image=lambda img: job.results.append(_image_payload(img)),
            )
            job.status = "cancelled" if job.cancel_flag.is_set() else "done"
        except (RequestError, BackendError) as e:
            job.status, job.error = "failed", str(e)
        except Exception:                      # never leak internals to the client
            log.exception("image job %s crashed", job.id)
            job.status, job.error = "failed", "Something went wrong while generating. Please try again."
        unused = job.req.n - len(job.results)
        if unused > 0:
            self.daily.give_back(job.user_id, unused)

    def _purge(self) -> None:
        cutoff = time.time() - self.ttl_s
        with self._lock:
            for jid in [j for j, job in self._jobs.items()
                        if job.created < cutoff and job.status not in ("queued", "running")]:
                del self._jobs[jid]
