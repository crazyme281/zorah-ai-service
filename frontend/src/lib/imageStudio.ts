/**
 * Client for the image studio (backend/imagegen, mounted at /studio).
 * Identical in the website and the mobile app - the only platform-specific
 * part is saveToDevice(), which picks the best save/share route available.
 *
 *   capabilities  -> engines, sizes, styles, edit filters, plan + daily usage
 *   generate      -> job id; poll until done (results arrive one image at a time)
 *   edit          -> convolution filters applied server-side to any image
 *   gallery       -> Supabase Storage (attachments bucket) + generated_images table
 */
import { Capacitor } from "@capacitor/core";
import { supabase } from "./supabase";

const BASE = import.meta.env.VITE_AI_BACKEND_URL;
const BUCKET = "attachments";

export class StudioError extends Error {
  constructor(message: string, public status = 0) {
    super(message);
  }
}

export interface EditSpec {
  id: string;
  label: string;
  default: number;
  min: number;
  max: number;
  desc: string;
}
export interface SizePreset {
  id: string;
  label: string;
  width: number;
  height: number;
}
export interface Capabilities {
  engines: { id: string; label: string; reproducible: boolean }[];
  sizes: SizePreset[];
  max_variations: number;
  max_prompt_chars: number;
  styles: string[];
  examples: string[];
  edits: EditSpec[];
  allowed: boolean;
  tier: string;
  daily_limit: number;
  used_today: number;
}
export interface Understood {
  kind: string;
  value: string;
  color?: string;
  position?: string;
}
export interface SceneInfo {
  understood: Understood[];
  ignored: string[];
  notes: string[];
  mode: string;
}
export interface StudioImage {
  image: string; // data URL
  seed: number;
  width: number;
  height: number;
  engine: string;
  engine_label: string;
  model_version: string;
  reproducible: boolean;
  scene: SceneInfo | null;
  elapsed_ms: number;
}
export interface Job {
  id: string;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  progress: { done: number; total: number };
  results: StudioImage[];
  error: string | null;
}
export interface GenerateParams {
  prompt: string;
  width: number;
  height: number;
  seed?: number | null;
  n: number;
  styles: string[];
  engine?: string;
  /** Refuse (with a message saying what can be drawn) instead of improvising an unrelated image. */
  strict?: boolean;
}
export interface EditOp {
  op: string;
  amount: number;
}

async function authHeader(): Promise<Record<string, string>> {
  const { data } = await supabase.auth.getSession();
  const token = data.session?.access_token;
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** fetch with a timeout. The free backend can need ~50s to wake, so the default is generous. */
async function call<T>(
  path: string,
  init: RequestInit & { timeoutMs?: number } = {},
  signal?: AbortSignal,
): Promise<T> {
  if (!BASE) throw new StudioError("The image studio isn't connected to a server yet.");
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), init.timeoutMs ?? 70_000);
  signal?.addEventListener("abort", () => ctrl.abort(), { once: true });
  try {
    const resp = await fetch(`${BASE}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...(await authHeader()), ...(init.headers ?? {}) },
      signal: ctrl.signal,
    });
    if (!resp.ok) {
      const body = await resp.json().catch(() => null);
      const detail = typeof body?.detail === "string" ? body.detail : "";
      throw new StudioError(detail || `Something went wrong (${resp.status}).`, resp.status);
    }
    return (await resp.json()) as T;
  } catch (e) {
    if (e instanceof StudioError) throw e;
    if (signal?.aborted) throw e;
    throw new StudioError(
      ctrl.signal.aborted ? "That took too long. The server may be waking up - try again." : "Couldn't reach the server.",
    );
  } finally {
    clearTimeout(timer);
  }
}

export const getCapabilities = () => call<Capabilities>("/studio/capabilities");

export async function generate(
  params: GenerateParams,
  onUpdate: (job: Job) => void,
  signal?: AbortSignal,
): Promise<Job> {
  const { job_id } = await call<{ job_id: string }>("/studio/generate", {
    method: "POST",
    body: JSON.stringify({ ...params, engine: params.engine ?? "auto" }),
  });
  const started = Date.now();
  let misses = 0;
  for (;;) {
    if (signal?.aborted) {
      void cancelJob(job_id);
      throw new DOMException("cancelled", "AbortError");
    }
    await new Promise((r) => setTimeout(r, 500));
    try {
      const job = await call<Job>(`/studio/jobs/${job_id}`, { timeoutMs: 20_000 }, signal);
      misses = 0;
      onUpdate(job);
      if (job.status === "done" || job.status === "cancelled") return job;
      if (job.status === "failed") throw new StudioError(job.error || "Couldn't create that image.");
    } catch (e) {
      if (e instanceof StudioError && e.status > 0) throw e; // a real server answer: stop
      if (signal?.aborted) throw e;
      if (++misses >= 4) throw e; // a few network blips are fine
    }
    if (Date.now() - started > 180_000) throw new StudioError("This is taking too long. Please try again.");
  }
}

export const cancelJob = (id: string) =>
  call(`/studio/jobs/${id}`, { method: "DELETE", timeoutMs: 10_000 }).catch(() => undefined);

export async function applyEdits(image: string, ops: EditOp[], format: "jpeg" | "png" = "jpeg") {
  return call<{ image: string; width: number; height: number; elapsed_ms: number }>("/studio/edit", {
    method: "POST",
    body: JSON.stringify({ image, ops, format }),
  });
}

/* ------------------------------------------------------------- gallery -- */

export interface GalleryItem {
  id: string;
  url: string;
  storage_path: string;
  kind: "generate" | "edit";
  prompt: string | null;
  seed: number | null;
  engine: string | null;
  model_version: string | null;
  reproducible: boolean;
  width: number;
  height: number;
  meta: Record<string, unknown>;
  created_at: string;
}

// generated_images is newer than the generated database.types.ts; keep the
// loose typing in this one place instead of editing generated code.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const table = () => (supabase as any).from("generated_images");

function dataUrlToBlob(dataUrl: string): Blob {
  const [head, b64] = dataUrl.split(",");
  const mime = head.match(/:(.*?);/)?.[1] ?? "image/png";
  const bin = atob(b64);
  const buf = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
  return new Blob([buf], { type: mime });
}

export async function saveToGallery(
  userId: string,
  dataUrl: string,
  info: {
    kind: "generate" | "edit";
    prompt?: string;
    seed?: number;
    engine?: string;
    model_version?: string;
    reproducible?: boolean;
    width: number;
    height: number;
    meta?: Record<string, unknown>;
  },
): Promise<GalleryItem> {
  const id = crypto.randomUUID();
  const ext = dataUrl.startsWith("data:image/png") ? "png" : "jpg";
  const path = `${userId}/generated/${id}.${ext}`;
  const blob = dataUrlToBlob(dataUrl);
  const up = await supabase.storage.from(BUCKET).upload(path, blob, { contentType: blob.type, upsert: false });
  if (up.error) throw new StudioError("Couldn't save to your gallery.");
  const { data: row, error } = await table()
    .insert({
      id,
      kind: info.kind,
      storage_path: path,
      prompt: info.prompt ?? null,
      seed: info.seed ?? null,
      engine: info.engine ?? null,
      model_version: info.model_version ?? null,
      reproducible: info.reproducible ?? false,
      width: info.width,
      height: info.height,
      meta: info.meta ?? {},
    })
    .select("*")
    .single();
  if (error) {
    await supabase.storage.from(BUCKET).remove([path]);
    throw new StudioError("Couldn't save to your gallery.");
  }
  return withUrl(row);
}

function withUrl(row: Omit<GalleryItem, "url">): GalleryItem {
  const { data } = supabase.storage.from(BUCKET).getPublicUrl(row.storage_path);
  return { ...row, url: data.publicUrl };
}

export async function listGallery(limit = 60): Promise<GalleryItem[]> {
  const { data, error } = await table().select("*").order("created_at", { ascending: false }).limit(limit);
  if (error) throw new StudioError("Couldn't load your gallery.");
  return (data as Omit<GalleryItem, "url">[]).map(withUrl);
}

export async function deleteFromGallery(item: GalleryItem): Promise<void> {
  const { error } = await table().delete().eq("id", item.id);
  if (error) throw new StudioError("Couldn't delete that image.");
  await supabase.storage.from(BUCKET).remove([item.storage_path]);
}

/** Fetch a stored image back as a data URL (for editing a gallery item). */
export async function urlToDataUrl(url: string): Promise<string> {
  const blob = await (await fetch(url)).blob();
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result as string);
    r.onerror = () => reject(new StudioError("Couldn't open that image."));
    r.readAsDataURL(blob);
  });
}

/* --------------------------------------------------------------- saving -- */

/**
 * Get an image onto the device. Browsers: a normal download. Inside the app a
 * download link does nothing, so use the system share sheet (which includes
 * "Save image") and fall back to opening the image.
 */
export async function saveToDevice(dataUrl: string, filename: string): Promise<"saved" | "shared" | "opened"> {
  const blob = dataUrlToBlob(dataUrl);
  const file = new File([blob], filename, { type: blob.type });
  const nav = navigator as Navigator & { canShare?: (d: ShareData) => boolean };
  if (Capacitor.isNativePlatform()) {
    if (nav.canShare?.({ files: [file] })) {
      try {
        await nav.share({ files: [file], title: filename });
        return "shared";
      } catch (e) {
        if ((e as Error).name === "AbortError") return "shared";
      }
    }
    window.open(URL.createObjectURL(blob), "_blank");
    return "opened";
  }
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10_000);
  return "saved";
}
