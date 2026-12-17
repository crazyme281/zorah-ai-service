"""
HTTP entrypoint for deployment (Render, or anywhere else running
ASGI). The CLI in main.py is unaffected and still works for local
testing — this is the second, separate way to run the same router.

Run locally:   uvicorn api:app --reload
Render runs:   uvicorn api:app --host 0.0.0.0 --port $PORT
"""
import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

import requests
from fastapi import BackgroundTasks, Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from router import AIRouter
from emotion.engine import EmotionEngine
from access.tiers import SubscriptionStore, Tier
from access.image_policy import ImageStore, ImageQuotaExceeded
from access.payments import (
    FlutterwaveClient,
    PaymentVerificationError,
    upgrade_plan,
    initiate_payment,
    create_hosted_checkout,
)
from access import devices as device_links
from access import apk as apk_releases
from access.db import select
from access import codefix_db
from access import codefix_pipeline
from training import engine as training_engine
from config import MAX_UPLOAD_ZIP_BYTES, MAX_CHAT_MESSAGES, MAX_CHAT_TEXT_CHARS, SLEEP_INTERVAL_S
from branding import scrub_result_for_user
import learned
from control import get_controls
from ops import capacity as capacity_planner
from safety.permissions import AuditEntry, AuditLog
from safety.autonomy import ApprovalQueue
from learned import provenance as learned_provenance
from config import API_KEYS, FLUTTERWAVE_SECRET_KEY, REQUEST_TIMEOUT, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
from utils.errors import AllProvidersFailedError

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

# Single shared instances for the process's lifetime. Subscription tier
# and image quota now live in Supabase (see access/db.py), so these are
# safe across restarts and multiple instances — only the emotion engine
# is still in-process state (see its own module for that tradeoff).
emotion_engine = EmotionEngine()
subscriptions = SubscriptionStore()
image_store = ImageStore(subscriptions)
flutterwave = FlutterwaveClient(FLUTTERWAVE_SECRET_KEY) if FLUTTERWAVE_SECRET_KEY else None
router = AIRouter(emotion_engine=emotion_engine, subscriptions=subscriptions)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Sleep/consolidation of the learned model on a schedule (0 = off).
    if learned.start_sleep_scheduler(SLEEP_INTERVAL_S):
        logging.info("learned: sleep cycle scheduled every %ss", SLEEP_INTERVAL_S)
    yield


app = FastAPI(title="Lite AI Router", lifespan=lifespan)

# Control plane (kill switch, budget caps, circuit breakers, decision records)
# is shared with the router; the audit log and approval queue back the admin
# endpoints at /admin/ops/*.
controls = get_controls()
audit_log = AuditLog()
approvals = ApprovalQueue()


# Comma-separated list, e.g. "https://your-frontend.onrender.com,http://localhost:5173"
allowed_origins = os.getenv("ALLOWED_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Unhandled errors are raised outside CORSMiddleware, so the default
    500 response carries no Access-Control-Allow-Origin header — the
    browser then reports a misleading "blocked by CORS policy" instead
    of the real error. Return the 500 ourselves, with the header."""
    logging.exception("Unhandled error on %s %s", request.method, request.url.path)
    origin = request.headers.get("origin")
    headers = {}
    if "*" in allowed_origins:
        headers["Access-Control-Allow-Origin"] = "*"
    elif origin and origin in allowed_origins:
        headers["Access-Control-Allow-Origin"] = origin
    return JSONResponse(
        status_code=500,
        content={"detail": f"Server error: {type(exc).__name__}: {str(exc)[:200]}"},
        headers=headers,
    )


def require_user(authorization: str | None = Header(default=None)) -> str:
    """FastAPI dependency: verifies the bearer token by asking Supabase
    who it belongs to (GET /auth/v1/user), rather than decoding the JWT
    ourselves — this way it's automatically correct if Supabase ever
    rotates its signing keys, and a revoked/expired token is rejected by
    the same authority that issued it. Defined here, near the top, since
    /payments/* and /account/* (below) need it just as much as the
    device-linking endpoints further down do — minting a login session
    and granting a paid tier are both too high-stakes to trust a bare
    client-supplied user_id for."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")

    resp = requests.get(
        f"{SUPABASE_URL}/auth/v1/user",
        headers={"apikey": SUPABASE_SERVICE_ROLE_KEY, "Authorization": authorization},
        timeout=REQUEST_TIMEOUT,
    )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="invalid or expired session")
    return resp.json()["id"]


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() or (request.client.host if request.client else "unknown"))


def enforce_limits(request: Request, session_id: str | None = None) -> None:
    """Per-IP and per-session sliding-window limits. Raises 429 with Retry-After."""
    ok, wait = controls.ip_limiter.hit(_client_ip(request))
    if ok and session_id:
        ok, wait = controls.session_limiter.hit(f"s:{session_id}")
    if not ok:
        raise HTTPException(status_code=429, detail="Too many requests - please slow down a little.",
                            headers={"Retry-After": str(wait)})


def validate_chat(messages: list[dict]) -> None:
    """Input validation: bounded number of messages and amount of text.
    Image data is not counted - it has its own upload limits."""
    if not messages:
        raise HTTPException(status_code=422, detail="messages must not be empty")
    if len(messages) > MAX_CHAT_MESSAGES:
        raise HTTPException(status_code=413, detail=f"too many messages (max {MAX_CHAT_MESSAGES})")
    total = 0
    for m in messages:
        c = m["content"]
        total += len(c) if isinstance(c, str) else sum(len(b.get("text") or "") for b in c if isinstance(b, dict))
    if total > MAX_CHAT_TEXT_CHARS:
        raise HTTPException(status_code=413, detail="conversation is too long - start a new chat")


class ChatMessage(BaseModel):
    role: str
    # A plain string for ordinary text turns, or a list of
    # {"type": "text"|"image_url", ...} blocks once the frontend has an
    # attachment on the message (see frontend/src/lib/aiBackend.ts).
    content: str | list[dict[str, Any]]


class ChatRequest(BaseModel):
    messages: list[ChatMessage]
    session_id: str
    user_id: str | None = None
    persona: bool = True


class ChatResponse(BaseModel):
    reply: str
    model_label: str


class TranscribeResponse(BaseModel):
    text: str


# ── AI Learning module ────────────────────────────────────────────────────
# Public, read-only educational content (no user data, no secrets). The same
# file also supplies what the learned model knows, so the two cannot drift.
@app.get("/learning/topics")
def learning_topics():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "learned", "content", "topics.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return {"topics": data["topics"]}


@app.get("/learning/model-info")
def learning_model_info():
    """Metadata, held-out metrics and live counters of the learned model."""
    return learned.model_info()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, request: Request):
    enforce_limits(request, req.session_id)
    messages = [m.model_dump() for m in req.messages]
    validate_chat(messages)
    try:
        result = router.chat(
            messages,
            persona=req.persona,
            session_id=req.session_id,
            user_id=req.user_id,
        )
    except AllProvidersFailedError as e:
        raise HTTPException(status_code=503, detail=str(e))

    return scrub_result_for_user(result)


# Words per SSE frame. This is NOT true token-by-token model streaming —
# none of the five providers behind this router are wired for it yet.
# This chunks the complete reply into a typing-speed stream so the
# frontend's existing /chat/stream consumer (streamAIBackend in
# aiBackend.ts) gets the progressive reveal it's already built for.
CHUNK_WORDS = 4
CHUNK_DELAY_S = 0.05


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request):
    enforce_limits(request, req.session_id)
    messages = [m.model_dump() for m in req.messages]
    validate_chat(messages)

    async def event_stream():
        try:
            result = await asyncio.to_thread(
                router.chat,
                messages,
                persona=req.persona,
                session_id=req.session_id,
                user_id=req.user_id,
            )
        except AllProvidersFailedError as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"
            return

        scrubbed = scrub_result_for_user(result)
        words = scrubbed["reply"].split(" ")
        for i in range(0, len(words), CHUNK_WORDS):
            chunk = " ".join(words[i : i + CHUNK_WORDS])
            if i + CHUNK_WORDS < len(words):
                chunk += " "
            yield f"data: {json.dumps({'delta': chunk, 'model_label': scrubbed['model_label']})}\n\n"
            await asyncio.sleep(CHUNK_DELAY_S)

        yield "data: [DONE]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


class SuggestionsRequest(BaseModel):
    user_message: str
    assistant_reply: str


class SuggestionsResponse(BaseModel):
    suggestions: list[str]


SUGGESTIONS_SYSTEM_PROMPT = (
    "You suggest natural follow-up questions for a chat assistant. Given the "
    "user's last message and the assistant's reply, propose exactly 3 short "
    "follow-up questions or requests the user might realistically want to ask "
    "next, specific to what was just discussed — never generic filler like "
    "'tell me more'. Each under 8 words. Respond with ONLY a JSON array of "
    "3 strings, nothing else — no markdown fences, no commentary."
)

# How much of each side of the exchange we'll actually send — long
# replies don't need to be sent in full for a next-question guess, and it
# keeps this call cheap regardless of how long the real answer ran.
SUGGESTIONS_CONTEXT_CHARS = 1200


@app.post("/suggestions", response_model=SuggestionsResponse)
def suggestions(req: SuggestionsRequest, request: Request):
    """
    Cheap, fast follow-up suggestions using Groq directly — bypassing the
    full router, since this needs no classification, persona, or fallback
    chain, just one quick well-formed reply. Called by the frontend after
    a message finishes streaming; never blocks or errors the main chat —
    any failure here just means no suggestion chips render.
    """
    enforce_limits(request)
    groq = router.providers.get("groq")
    if groq is None:
        return {"suggestions": []}
    ok, _ = controls.budget.check("groq")
    if not ok:  # suggestions are optional - never spend past a hard cap on them
        return {"suggestions": []}

    user_text = req.user_message[:SUGGESTIONS_CONTEXT_CHARS]
    reply_text = req.assistant_reply[:SUGGESTIONS_CONTEXT_CHARS]
    prompt = f"User: {user_text}\n\nAssistant: {reply_text}"

    try:
        raw = groq.chat(
            [
                {"role": "system", "content": SUGGESTIONS_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            max_tokens=150,
            temperature=0.7,
        )
        cleaned = raw.strip().strip("`")
        if cleaned[:4].lower() == "json":
            cleaned = cleaned[4:].strip()
        parsed = json.loads(cleaned)
        items = [str(s).strip() for s in parsed if isinstance(s, str) and s.strip()]
        return {"suggestions": items[:3]}
    except Exception as e:
        logging.warning("suggestions generation failed: %s", e)
        return {"suggestions": []}


GROQ_TRANSCRIBE_ENDPOINT = "https://api.groq.com/openai/v1/audio/transcriptions"


@app.post("/transcribe", response_model=TranscribeResponse)
async def transcribe(request: Request, audio: UploadFile = File(...)):
    """
    Server-side speech-to-text for browsers with no SpeechRecognition —
    see transcribeAudio in aiBackend.ts. Uses Groq's hosted Whisper
    endpoint since GROQ_API_KEY is already configured for chat.
    """
    enforce_limits(request)
    if not API_KEYS["groq"]:
        raise HTTPException(status_code=503, detail="transcription not configured")

    audio_bytes = await audio.read()
    if len(audio_bytes) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="audio file too large")
    files = {"file": (audio.filename or "recording.webm", audio_bytes, audio.content_type or "audio/webm")}
    data = {"model": "whisper-large-v3"}
    headers = {"Authorization": f"Bearer {API_KEYS['groq']}"}

    try:
        resp = await asyncio.to_thread(
            requests.post,
            GROQ_TRANSCRIBE_ENDPOINT,
            headers=headers,
            files=files,
            data=data,
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as e:
        raise HTTPException(status_code=503, detail=f"transcription request failed: {e}")

    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"transcription failed: {resp.text[:200]}")

    return {"text": resp.json().get("text", "")}


# ---------------------------------------------------------------------------
# Plan / quota / payments
# ---------------------------------------------------------------------------

class AuthorizeUploadRequest(BaseModel):
    user_id: str
    # Client-generated UUID, also used as the Storage path — lets the
    # backend track this specific image's retention clock, not just
    # the daily quota count.
    image_id: str


class SelectPlanRequest(BaseModel):
    tier: str  # "FREE" only — paid tiers go through /payments/initiate + /payments/verify


class InitiatePaymentRequest(BaseModel):
    tier: str  # "GO" or "PRO"


class HostedCheckoutRequest(BaseModel):
    tx_ref: str  # from /payments/initiate
    email: str


class VerifyPaymentRequest(BaseModel):
    tier: str  # "GO" or "PRO" — must match what was initiated
    transaction_id: str  # Flutterwave's own numeric id, from the checkout callback


@app.get("/account/plan")
def get_plan(user_id: str = Depends(require_user)):
    """Tier + subscription window + today's image quota, for the frontend
    to render (plan badge, grace-period banner, 'N of 6 images used')."""
    status = subscriptions.status_for(user_id)
    quota = image_store.remaining_today(user_id)
    return {**status, "image_quota": quota}


@app.post("/account/plan/select")
def select_plan(req: SelectPlanRequest, user_id: str = Depends(require_user)):
    """Onboarding only picks FREE for free — Go/Pro must go through
    /payments/initiate + /payments/verify, the only path a paid tier
    gets granted through."""
    if req.tier != Tier.FREE.value:
        raise HTTPException(
            status_code=400,
            detail="Go/Pro require a verified payment — see /payments/initiate.",
        )
    subscriptions.set_free(user_id)
    return subscriptions.status_for(user_id)


@app.post("/payments/initiate")
def start_payment(req: InitiatePaymentRequest, user_id: str = Depends(require_user)):
    """Step 1 of paying for Go/Pro — called the moment 'Pay Now' is
    tapped, before Flutterwave's checkout widget even opens. Records
    which account is about to pay for which tier, so /payments/verify
    can later refuse any transaction that doesn't match this record."""
    if flutterwave is None:
        raise HTTPException(status_code=503, detail="payments not configured")
    try:
        tier = Tier(req.tier)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"unknown tier '{req.tier}'")

    try:
        return initiate_payment(user_id, tier)
    except PaymentVerificationError as e:
        raise HTTPException(status_code=400, detail=str(e))


# Where the hosted checkout sends the customer back to. The mobile app
# registers this scheme in AndroidManifest.xml (see PAYMENT_REDIRECT in
# frontend/src/lib/nativePayment.ts — keep the two in sync).
APP_PAYMENT_DEEP_LINK = "ai.zorah.app://payment/callback"


def _public_base_url(request: Request) -> str:
    """The backend's own public https URL. Set PUBLIC_BACKEND_URL on Render
    if the auto-detected one is ever wrong."""
    configured = os.getenv("PUBLIC_BACKEND_URL")
    if configured:
        return configured.rstrip("/")
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and "localhost" not in base and "127.0.0.1" not in base:
        base = "https://" + base[len("http://"):]
    return base


@app.post("/payments/hosted-link")
def hosted_checkout_link(
    req: HostedCheckoutRequest, request: Request, user_id: str = Depends(require_user)
):
    """Mobile app: returns a Flutterwave hosted-checkout URL for a payment
    already created by /payments/initiate. The app opens it in a browser tab
    (the inline widget can't run inside an Android WebView) and is brought
    back through /payments/return -> the app's deep link."""
    if flutterwave is None:
        raise HTTPException(status_code=503, detail="payments not configured")
    redirect_url = f"{_public_base_url(request)}/payments/return"
    try:
        link = create_hosted_checkout(user_id, req.tx_ref, req.email, redirect_url, flutterwave)
    except PaymentVerificationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"link": link}


@app.get("/payments/return", response_class=HTMLResponse)
def payment_return(
    status: str = "",
    tx_ref: str = "",
    transaction_id: str = "",
):
    """Flutterwave redirects the customer's browser here after paying. It
    carries no secrets and grants nothing — it only hands the result to the
    app, which then calls /payments/verify (the only step that can grant a
    tier, after checking with Flutterwave directly)."""
    from html import escape
    from urllib.parse import urlencode

    query = urlencode({"status": status, "tx_ref": tx_ref, "transaction_id": transaction_id})
    target = f"{APP_PAYMENT_DEEP_LINK}?{query}"
    safe = escape(target, quote=True)
    page = f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Returning to Zorah AI</title>
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#08080a;color:#f3ead2;
font-family:system-ui,sans-serif;text-align:center;padding:24px}}
a{{display:inline-block;margin-top:18px;padding:14px 26px;border-radius:999px;
background:linear-gradient(135deg,#f5d77a,#c9972b);color:#1a1405;font-weight:600;text-decoration:none}}
</style></head>
<body><div><h2>Returning to Zorah AI&hellip;</h2>
<p>If the app doesn&rsquo;t open on its own, tap the button.</p>
<a href="{safe}">Open Zorah AI</a></div>
<script>setTimeout(function(){{window.location.href={json.dumps(target)};}},150);</script>
</body></html>"""
    return HTMLResponse(page)


# Image studio: generate / edit images (imagegen/). Mounted under /studio.
from imagegen.routes import build_router as _build_studio_router
studio_router = _build_studio_router(
    require_user=require_user, subscriptions=subscriptions, enforce_limits=enforce_limits,
)
app.include_router(studio_router)


@app.post("/images/authorize")
def authorize_upload(req: AuthorizeUploadRequest):
    """
    Called by the frontend (attachments.ts) right before an image is
    compressed and uploaded to Storage — the only place quota is
    actually decremented. A rejected call here means the upload never
    happens, so quota can't be burned by a failed or duplicate attempt.
    """
    try:
        quota = image_store.record_upload(req.user_id, req.image_id)
    except ImageQuotaExceeded as e:
        raise HTTPException(
            status_code=429,
            detail=f"You've used all {e.limit} images for today on the {e.tier} plan. "
            f"Try again tomorrow, or upgrade for a higher daily limit.",
        )
    return {"authorized": True, "image_quota": quota}


class ResyncImageRequest(BaseModel):
    image_id: str
    device_has_it: bool


@app.get("/images/{image_id}/availability")
def image_availability(image_id: str):
    """
    What the AI layer (or the frontend, before referencing an old
    attachment) should check before assuming an image is still visible
    server-side. Never reports "available" for something that's aged
    out of SERVER_RETENTION — see access/image_policy.py.
    """
    return image_store.access_result(image_id)


@app.post("/images/resync")
def resync_image(req: ResyncImageRequest):
    """
    Called when the frontend still has an image on-device that the
    server has aged out — refreshes the server's retention clock so it
    becomes available again. If the device doesn't have it either,
    this is a no-op and the image stays unavailable.
    """
    resynced = image_store.resync_from_device(req.image_id, req.device_has_it)
    return {"resynced": resynced, **image_store.access_result(req.image_id)}


@app.post("/payments/verify")
def verify_payment(req: VerifyPaymentRequest, user_id: str = Depends(require_user)):
    """Step 2 — called once Flutterwave's checkout widget reports
    success. See access/payments.py:upgrade_plan for the full trust
    chain this goes through before any tier is actually granted."""
    if flutterwave is None:
        raise HTTPException(status_code=503, detail="payments not configured")
    try:
        tier = Tier(req.tier)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"unknown tier '{req.tier}'")

    try:
        result = upgrade_plan(user_id, req.transaction_id, tier, flutterwave, subscriptions)
    except PaymentVerificationError as e:
        raise HTTPException(status_code=402, detail=str(e))

    return result

# =============================================================================
# Device linking
#
# Every endpoint below that acts on an account requires a real Supabase
# access token, via require_user() defined near the top of this file
# (moved there once /payments/* needed it too — minting a login session
# and granting a paid tier are both too high-stakes to trust a bare
# client-supplied user_id for).
# =============================================================================

class LinkStartResponse(BaseModel):
    code: str
    expires_in: int


class LinkConsumeRequest(BaseModel):
    code: str
    device_installation_id: str
    platform: str
    push_token: str | None = None


class LinkConsumeResponse(BaseModel):
    access_token: str
    refresh_token: str
    expires_in: int
    user_id: str


class RegisterDeviceRequest(BaseModel):
    device_installation_id: str
    platform: str
    push_token: str | None = None


class RevokeDeviceRequest(BaseModel):
    device_id: str


class DeviceOut(BaseModel):
    id: str
    device_installation_id: str
    platform: str
    linked_at: str
    last_seen: str
    revoked_at: str | None = None


@app.post("/devices/link/start", response_model=LinkStartResponse)
def devices_link_start(user_id: str = Depends(require_user)):
    """Called from the website (already authenticated) to generate a
    pairing code for the mobile app to consume."""
    return device_links.start_link(user_id)


@app.post("/devices/link/consume", response_model=LinkConsumeResponse)
def devices_link_consume(req: LinkConsumeRequest):
    """Called from the mobile app, deliberately without a session — the
    code itself is the credential here. See device_links.consume_link for
    why that's safe."""
    try:
        session = device_links.consume_link(
            req.code, req.device_installation_id, req.platform, req.push_token
        )
    except device_links.InvalidOrExpiredCode as e:
        raise HTTPException(status_code=400, detail=str(e))
    except device_links.DeviceLinkError as e:
        logging.error("device link session mint failed: %s", e)
        raise HTTPException(status_code=502, detail=f"couldn't complete sign-in ({e})")
    return session


@app.post("/devices/register")
def devices_register(req: RegisterDeviceRequest, user_id: str = Depends(require_user)):
    """Called after a normal Google/password login (any platform) so
    every login path — not just the pairing-code one — ends up recorded
    in user_devices."""
    device_links.register_device(user_id, req.device_installation_id, req.platform, req.push_token)
    return {"ok": True}


@app.get("/devices", response_model=list[DeviceOut])
def devices_list(user_id: str = Depends(require_user)):
    return device_links.list_devices(user_id)


@app.post("/devices/revoke")
def devices_revoke(req: RevokeDeviceRequest, user_id: str = Depends(require_user)):
    device_links.revoke_device(user_id, req.device_id)
    return {"ok": True}


@app.get("/devices/self")
def devices_self(device_installation_id: str, user_id: str = Depends(require_user)):
    """Polled by the app itself (on foreground) to notice its own
    revocation — see the note on revoke_device() for why this is a
    check-in model rather than instant token kill."""
    status = device_links.device_status(user_id, device_installation_id)
    if status is None:
        return {"known": False, "revoked": False}
    device_links.touch_device(user_id, device_installation_id)
    return {"known": True, "revoked": status["revoked_at"] is not None}


# =============================================================================
# APK releases — "Get App" download, admin management, and auto-update.
#
# The Android app and the website are the same Capacitor build (see the
# other repo, zorah-mobile) — "admin exists only on the web" is enforced
# here in two independent ways: the frontend never routes to the admin
# page when Capacitor.isNativePlatform() is true, AND every admin endpoint
# below requires role == 'admin' looked up fresh from profiles on every
# call, so hiding the UI is a courtesy, not the actual security boundary.
# =============================================================================

def require_admin(user_id: str = Depends(require_user)) -> str:
    rows = select("profiles", {"user_id": f"eq.{user_id}", "select": "role", "limit": "1"})
    if not rows or rows[0].get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin access required")
    return user_id


class ApkOut(BaseModel):
    version: str
    version_code: int
    file_name: str
    file_size: int
    uploaded_at: str


class ApkAdminOut(ApkOut):
    id: str
    package_name: str
    storage_path: str
    uploaded_by: str


class ApkDownloadOut(BaseModel):
    url: str
    expires_in: int
    version: str
    version_code: int
    file_name: str
    file_size: int


class PopupMarkRequest(BaseModel):
    popup_type: str


@app.get("/admin/apk")
def admin_apk_current(user_id: str = Depends(require_admin)):
    current = apk_releases.get_current()
    return {"exists": current is not None, "release": current}


@app.post("/admin/apk/upload", response_model=ApkAdminOut)
async def admin_apk_upload(file: UploadFile = File(...), user_id: str = Depends(require_admin)):
    if not file.filename.lower().endswith(".apk"):
        raise HTTPException(status_code=400, detail="only .apk files are accepted")

    data = await file.read()
    try:
        return apk_releases.upload_release(data, file.filename, user_id)
    except apk_releases.ApkAlreadyExists as e:
        raise HTTPException(status_code=409, detail=str(e))
    except apk_releases.InvalidApkFile as e:
        raise HTTPException(status_code=400, detail=str(e))
    except apk_releases.StorageUploadFailed as e:
        # 502: the file was valid, this is genuinely "the upstream
        # (Storage) call failed" — distinct from a 400 (bad input) so
        # the admin isn't told to re-check the file when the file was
        # never the problem.
        raise HTTPException(status_code=502, detail=str(e))


@app.delete("/admin/apk")
def admin_apk_delete(user_id: str = Depends(require_admin)):
    try:
        apk_releases.delete_current()
    except apk_releases.NoCurrentApk as e:
        raise HTTPException(status_code=404, detail=str(e))
    except apk_releases.DeleteFailed as e:
        # 502 = the upstream (Supabase) call failed, not this request.
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True}


@app.get("/apk/current", response_model=ApkOut | None)
def apk_current(user_id: str = Depends(require_user)):
    current = apk_releases.get_current()
    if current is None:
        return None
    return {
        "version": current["version"],
        "version_code": current["version_code"],
        "file_name": current["file_name"],
        "file_size": current["file_size"],
        "uploaded_at": current["uploaded_at"],
    }


@app.get("/apk/download", response_model=ApkDownloadOut)
def apk_download(user_id: str = Depends(require_user)):
    try:
        return apk_releases.signed_download_url()
    except apk_releases.NoCurrentApk as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/apk/popup/should-show")
def apk_popup_should_show(popup_type: str, user_id: str = Depends(require_user)):
    if popup_type not in ("promo", "outdated"):
        raise HTTPException(status_code=400, detail="popup_type must be 'promo' or 'outdated'")
    return {"show": apk_releases.should_show_popup(user_id, popup_type)}


@app.post("/apk/popup/mark-shown")
def apk_popup_mark_shown(req: PopupMarkRequest, user_id: str = Depends(require_user)):
    if req.popup_type not in ("promo", "outdated"):
        raise HTTPException(status_code=400, detail="popup_type must be 'promo' or 'outdated'")
    apk_releases.mark_popup_shown(user_id, req.popup_type)
    return {"ok": True}


# =============================================================================
# Code Fixer — see access/codefix_pipeline.py for the actual pipeline.
# Every job is scoped to the uploader's verified user_id; codefix_db's
# get_job()/list_jobs() filter by it on every read, so a job_id alone is
# never enough to see someone else's upload, report, or result.
# =============================================================================

class CodeFixerJobOut(BaseModel):
    id: str
    status: str
    project_type: str | None = None
    original_file_name: str
    attempts: int
    problems_found: list
    files_changed: list
    dependencies_changed: dict
    validation: dict
    unresolved_issues: list
    final_status: str | None = None
    error: str | None = None
    created_at: str
    updated_at: str


@app.post("/code-fixer/jobs", response_model=CodeFixerJobOut)
async def create_code_fixer_job(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    user_id: str = Depends(require_user),
):
    if not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="only .zip files are accepted")

    data = await file.read()
    if len(data) > MAX_UPLOAD_ZIP_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"file exceeds the {MAX_UPLOAD_ZIP_BYTES // (1024*1024)}MB limit",
        )
    if data[:4] != b"PK\x03\x04":
        raise HTTPException(status_code=400, detail="not a valid zip file")

    job = codefix_db.create_job(user_id, file.filename, upload_path="")
    upload_path = codefix_pipeline.store_upload(job["id"], data)
    codefix_db.update_job(job["id"], upload_path=upload_path)

    # Returns immediately with status "queued" — the actual pipeline runs
    # after the response goes out, updating the job row as it progresses.
    # The frontend finds out what's happening by polling GET
    # /code-fixer/jobs/{id}, not by this request staying open.
    background_tasks.add_task(codefix_pipeline.run_job, job["id"], data)

    return job


@app.get("/code-fixer/jobs", response_model=list[CodeFixerJobOut])
def list_code_fixer_jobs(user_id: str = Depends(require_user)):
    return codefix_db.list_jobs(user_id)


@app.get("/code-fixer/jobs/{job_id}", response_model=CodeFixerJobOut)
def get_code_fixer_job(job_id: str, user_id: str = Depends(require_user)):
    job = codefix_db.get_job(job_id, user_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@app.get("/code-fixer/jobs/{job_id}/download")
def download_code_fixer_result(job_id: str, user_id: str = Depends(require_user)):
    job = codefix_db.get_job(job_id, user_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    if job["status"] != "complete" or not job.get("result_path"):
        raise HTTPException(status_code=409, detail="this job doesn't have a result ready yet")
    url = codefix_pipeline.signed_url(codefix_pipeline.RESULT_BUCKET, job["result_path"])
    return {"url": url, "expires_in": 300}


# ---------------------------------------------------------------------------
# Training (Go and Pro) — AI-generated learning paths. Progress itself is
# saved by the app straight to Supabase (training_courses, RLS-protected);
# these endpoints only generate content, so every one re-checks the plan
# server-side rather than trusting the app's own gating.
# ---------------------------------------------------------------------------
class TrainingLesson(BaseModel):
    id: str = Field(default="", max_length=20)
    title: str = Field(max_length=200)
    summary: str = Field(default="", max_length=400)


class TrainingCourseCtx(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    is_coding: bool = False
    language: str | None = Field(default=None, max_length=40)
    level: str | None = Field(default=None, max_length=40)
    stage: str = Field(default="basic", max_length=20)
    course_title: str = Field(default="", max_length=200)


class TrainingCurriculumRequest(TrainingCourseCtx):
    focus: str | None = Field(default=None, max_length=400)


class TrainingLessonRequest(TrainingCourseCtx):
    lesson: TrainingLesson
    outline: list[str] = Field(default_factory=list, max_length=40)
    mastery: dict = Field(default_factory=dict)


class TrainingAnswerRequest(BaseModel):
    subject: str = Field(max_length=200)
    lesson_title: str = Field(max_length=200)
    question: str = Field(max_length=800)
    user_answer: str = Field(max_length=2000)
    reference: str = Field(default="", max_length=1000)
    options: list[str] | None = None
    was_correct: bool | None = None


class TrainingTaskRequest(TrainingCourseCtx):
    lesson: TrainingLesson
    performance: dict = Field(default_factory=dict)


class TrainingReviewRequest(BaseModel):
    subject: str = Field(max_length=200)
    language: str | None = Field(default=None, max_length=40)
    task: dict
    submission: str = Field(max_length=14000)
    mode: str = Field(default="review", pattern="^(review|tests)$")
    run_result: dict | None = None
    all_tests_passed: bool = False


class TrainingQuizRequest(TrainingCourseCtx):
    lesson: TrainingLesson
    performance: dict = Field(default_factory=dict)


def require_training(user_id: str = Depends(require_user)) -> str:
    """Go and Pro only — subscriptions.entitlements_for() reads the tier
    from the database and applies the expiry sweep, never a client claim."""
    if not subscriptions.entitlements_for(user_id).can_use_teaching:
        raise HTTPException(status_code=403, detail="Training is available on the Go and Pro plans.")
    return user_id


def _training_call(fn, **kwargs):
    try:
        return fn(router.providers, **kwargs)
    except training_engine.TrainingGenerationError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/training/access")
def training_access(user_id: str = Depends(require_user)):
    ent = subscriptions.entitlements_for(user_id)
    return {"allowed": ent.can_use_teaching}


@app.post("/training/curriculum")
def training_curriculum(req: TrainingCurriculumRequest, user_id: str = Depends(require_training)):
    return _training_call(training_engine.generate_curriculum, subject=req.subject, is_coding=req.is_coding,
                          language=req.language, level=req.level, stage=req.stage, focus=req.focus)


@app.post("/training/lesson")
def training_lesson(req: TrainingLessonRequest, user_id: str = Depends(require_training)):
    return _training_call(training_engine.generate_lesson, subject=req.subject, is_coding=req.is_coding,
                          language=req.language, level=req.level, stage=req.stage, course_title=req.course_title,
                          lesson=req.lesson.model_dump(), outline=req.outline, mastery=req.mastery)


@app.post("/training/answer")
def training_answer(req: TrainingAnswerRequest, user_id: str = Depends(require_training)):
    return _training_call(training_engine.respond_to_answer, subject=req.subject, lesson_title=req.lesson_title,
                          question=req.question, user_answer=req.user_answer, reference=req.reference,
                          was_correct=req.was_correct, options=req.options)


@app.post("/training/task")
def training_task(req: TrainingTaskRequest, user_id: str = Depends(require_training)):
    return _training_call(training_engine.generate_task, subject=req.subject, is_coding=req.is_coding,
                          language=req.language, level=req.level, stage=req.stage, course_title=req.course_title,
                          lesson=req.lesson.model_dump(), performance=req.performance)


@app.post("/training/task/review")
def training_task_review(req: TrainingReviewRequest, user_id: str = Depends(require_training)):
    return _training_call(training_engine.review_task, subject=req.subject, language=req.language, task=req.task,
                          submission=req.submission, mode=req.mode, run_result=req.run_result,
                          all_tests_passed=req.all_tests_passed)


@app.post("/training/quiz")
def training_quiz(req: TrainingQuizRequest, user_id: str = Depends(require_training)):
    return _training_call(training_engine.generate_quiz, subject=req.subject, is_coding=req.is_coding,
                          language=req.language, level=req.level, stage=req.stage, course_title=req.course_title,
                          lesson=req.lesson.model_dump(), performance=req.performance)


# =============================================================================
# Admin operations (hosted-scale control plane). Every endpoint requires
# role == 'admin' looked up fresh on every call (require_admin above).
# Changes are written to the audit log; none of them can be reached from chat.
# =============================================================================
def _admin_audit(user_id: str, action: str, reason: str) -> None:
    from datetime import datetime, timezone
    audit_log.record(AuditEntry(datetime.now(timezone.utc), f"admin:{user_id}", action, True, reason, level=3))


class KillSwitchRequest(BaseModel):
    learning: bool | None = None
    actions: bool | None = None
    reason: str = Field(default="", max_length=300)


@app.get("/admin/ops/status")
def ops_status(user_id: str = Depends(require_admin)):
    """One call for the whole dashboard: alerts, kill switch, budget, provider
    circuits, metrics, rate limits, learned-model registry, pending approvals."""
    return {
        **controls.snapshot(),
        "emotion_memory": emotion_engine.stats(),
        "learned": learned.admin_info(),
        "approvals_pending": approvals.list("pending"),
    }


@app.post("/admin/ops/killswitch")
def ops_killswitch(req: KillSwitchRequest, user_id: str = Depends(require_admin)):
    status = controls.killswitch.set(learning=req.learning, actions=req.actions, reason=req.reason, by=user_id)
    _admin_audit(user_id, "kill_switch", f"learning={req.learning} actions={req.actions} reason={req.reason[:80]}")
    return status


@app.get("/admin/ops/decisions")
def ops_decisions(limit: int = 50, user_id: str = Depends(require_admin)):
    """Recent decision records: route, provider, latency, attempts. No message text."""
    return {"decisions": controls.observability.recent(limit)}


@app.get("/admin/ops/audit")
def ops_audit(limit: int = 100, user_id: str = Depends(require_admin)):
    entries = audit_log.entries[-max(1, min(limit, 500)):][::-1]
    return {"entries": [{"ts": e.timestamp.isoformat(timespec="seconds"), "session": e.session_id,
                         "action": e.action, "allowed": e.allowed, "reason": e.reason, "level": e.level}
                        for e in entries]}


@app.get("/admin/ops/approvals")
def ops_approvals(status: str | None = None, user_id: str = Depends(require_admin)):
    return {"approvals": approvals.list(status)}


@app.post("/admin/ops/approvals/{ticket_id}/{decision}")
def ops_decide(ticket_id: str, decision: str, user_id: str = Depends(require_admin)):
    if decision not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="decision must be 'approve' or 'reject'")
    ticket = approvals.decide(ticket_id, decision == "approve", by=user_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="no pending ticket with that id")
    _admin_audit(user_id, f"approval_{decision}", f"ticket {ticket_id} for {ticket['action']}")
    return ticket


@app.post("/admin/ops/learned/sleep")
def ops_sleep(user_id: str = Depends(require_admin)):
    """Run one sleep/consolidation cycle now: train a candidate, run the gate, promote or discard."""
    result = learned.sleep_cycle(by=f"admin:{user_id}")
    _admin_audit(user_id, "sleep_cycle", str(result.get("gate") or result.get("reason")))
    return result


@app.post("/admin/ops/learned/rollback")
def ops_rollback(user_id: str = Depends(require_admin)):
    meta = learned.rollback(by=user_id)
    if meta is None:
        raise HTTPException(status_code=409, detail="there is no previous version to roll back to")
    _admin_audit(user_id, "model_rollback", "rolled back the learned model")
    return learned.admin_info()


@app.post("/admin/ops/learned/unpin")
def ops_unpin(user_id: str = Depends(require_admin)):
    learned.unpin(by=user_id)
    _admin_audit(user_id, "model_unpin", "unpinned the learned model")
    return learned.admin_info()


@app.get("/admin/ops/provenance")
def ops_provenance(user_id: str = Depends(require_admin)):
    return learned_provenance.register()


@app.get("/admin/ops/capacity")
def ops_capacity(params: float, tokens: float | None = None, gpus: int = 1, user_id: str = Depends(require_admin)):
    """Size a language-model training run before spending (document, Section 5)."""
    if not (1e6 <= params <= 1e13):
        raise HTTPException(status_code=400, detail="params must be between 1e6 and 1e13")
    if gpus < 1 or gpus > 100_000:
        raise HTTPException(status_code=400, detail="gpus must be between 1 and 100000")
    return {"plan": capacity_planner.plan_language_model(params, tokens, gpus), "ladder": capacity_planner.LADDER}