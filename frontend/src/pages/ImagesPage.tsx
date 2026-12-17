/**
 * Images studio: Create / Edit / Gallery. Same file in the website and the
 * mobile app. All pixels are made server-side (backend/imagegen); this page
 * only drives it and shows what came back, including how the prompt was read.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import {
  IonPage,
  IonContent,
  IonIcon,
  IonModal,
  IonSegment,
  IonSegmentButton,
  IonLabel,
  IonSpinner,
  useIonRouter,
} from "@ionic/react";
import {
  sparklesOutline,
  brushOutline,
  imagesOutline,
  downloadOutline,
  trashOutline,
  closeOutline,
  lockClosedOutline,
  cloudUploadOutline,
  refreshOutline,
  addOutline,
  removeOutline,
  checkmarkCircleOutline,
  alertCircleOutline,
} from "ionicons/icons";
import { TopBar } from "../components/TopBar";
import { useAuth } from "../hooks/useAuth";
import { compressImage } from "../lib/attachments";
import {
  type Capabilities,
  type EditOp,
  type GalleryItem,
  type SceneInfo,
  type StudioImage,
  StudioError,
  applyEdits,
  deleteFromGallery,
  generate,
  getCapabilities,
  listGallery,
  saveToDevice,
  saveToGallery,
  urlToDataUrl,
} from "../lib/imageStudio";
import "./images.css";

type Tab = "create" | "edit" | "gallery";
type SaveState = GalleryItem | "saving" | "failed" | undefined;
interface Card extends StudioImage {
  saved?: SaveState;
}

function errText(e: unknown): string {
  return e instanceof StudioError ? e.message : "Something went wrong. Please try again.";
}

/** "How I read it": what the engine understood vs. what it ignored. */
function ReadChips({ scene }: { scene: SceneInfo | null }) {
  if (!scene) return null;
  const parts = scene.understood.map((u, i) => (
    <span className="studio-chip studio-chip--read" key={`u${i}`}>
      {u.color ? `${u.color} ` : ""}
      {u.value}
      {u.position ? `, ${u.position}` : ""}
    </span>
  ));
  const ignored = scene.ignored.map((w) => (
    <span className="studio-chip studio-chip--ignored" key={`i${w}`} title="Not part of this engine's vocabulary yet">
      {w}
    </span>
  ));
  if (!parts.length && !ignored.length) return null;
  return (
    <div className="studio-read" aria-label="How your description was read">
      {parts}
      {ignored}
    </div>
  );
}

export function ImagesPage() {
  const router = useIonRouter();
  const { user } = useAuth();
  const [tab, setTab] = useState<Tab>("create");
  const [caps, setCaps] = useState<Capabilities | null>(null);
  const [capsError, setCapsError] = useState("");

  /* create */
  const [prompt, setPrompt] = useState("");
  const [sizeId, setSizeId] = useState("square");
  const [count, setCount] = useState(1);
  const [seedText, setSeedText] = useState("");
  const [styles, setStyles] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState({ done: 0, total: 0 });
  const [cards, setCards] = useState<Card[]>([]);
  const [error, setError] = useState("");
  const abortRef = useRef<AbortController | null>(null);

  /* edit */
  const [source, setSource] = useState<string | null>(null);
  const [ops, setOps] = useState<EditOp[]>([]);
  const [edited, setEdited] = useState<{ image: string; width: number; height: number } | null>(null);
  const [showOriginal, setShowOriginal] = useState(false);
  const [editBusy, setEditBusy] = useState(false);
  const [editError, setEditError] = useState("");
  const [editSaved, setEditSaved] = useState<SaveState>();
  const fileRef = useRef<HTMLInputElement>(null);

  /* gallery */
  const [gallery, setGallery] = useState<GalleryItem[] | null>(null);
  const [galleryError, setGalleryError] = useState("");
  const [open, setOpen] = useState<GalleryItem | null>(null);

  const refreshCaps = useCallback(() => {
    getCapabilities()
      .then((c) => {
        setCaps(c);
        setCapsError("");
      })
      .catch((e) => setCapsError(errText(e)));
  }, []);
  useEffect(refreshCaps, [refreshCaps]);

  const loadGallery = useCallback(() => {
    listGallery()
      .then((g) => {
        setGallery(g);
        setGalleryError("");
      })
      .catch((e) => setGalleryError(errText(e)));
  }, []);
  useEffect(() => {
    if (tab === "gallery" && caps?.allowed) loadGallery();
  }, [tab, caps?.allowed, loadGallery]);

  const size = caps?.sizes.find((s) => s.id === sizeId) ?? caps?.sizes[0];

  /* ------------------------------------------------------------ create -- */

  async function onGenerate() {
    if (!caps || !size || !prompt.trim() || busy) return;
    const seed = seedText.trim() === "" ? null : Number(seedText);
    if (seed !== null && (!Number.isInteger(seed) || seed < 0)) {
      setError("Seed must be a whole number, 0 or higher.");
      return;
    }
    setError("");
    setBusy(true);
    setCards([]);
    setProgress({ done: 0, total: count });
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const savedIdx = new Set<number>();
    try {
      await generate(
        { prompt: prompt.trim(), width: size.width, height: size.height, seed, n: count, styles },
        (job) => {
          setProgress(job.progress);
          setCards((prev) => job.results.map((r, i) => ({ ...r, saved: prev[i]?.saved })));
          job.results.forEach((r, i) => {
            if (savedIdx.has(i) || !user) return;
            savedIdx.add(i);
            setCards((c) => c.map((x, k) => (k === i ? { ...x, saved: "saving" } : x)));
            saveToGallery(user.id, r.image, {
              kind: "generate",
              prompt: prompt.trim(),
              seed: r.seed,
              engine: r.engine,
              model_version: r.model_version,
              reproducible: r.reproducible,
              width: r.width,
              height: r.height,
              meta: { scene: r.scene },
            })
              .then((item) => setCards((c) => c.map((x, k) => (k === i ? { ...x, saved: item } : x))))
              .catch(() => setCards((c) => c.map((x, k) => (k === i ? { ...x, saved: "failed" } : x))));
          });
        },
        ctrl.signal,
      );
      refreshCaps();
    } catch (e) {
      if ((e as Error).name !== "AbortError") setError(errText(e));
    } finally {
      setBusy(false);
      abortRef.current = null;
    }
  }

  function toggleStyle(s: string) {
    setStyles((cur) => (cur.includes(s) ? cur.filter((x) => x !== s) : [...cur, s]));
  }

  /* -------------------------------------------------------------- edit -- */

  function openInEdit(dataUrl: string) {
    setSource(dataUrl);
    setEdited(null);
    setOps([]);
    setEditError("");
    setEditSaved(undefined);
    setOpen(null);
    setTab("edit");
  }

  async function openGalleryInEdit(item: GalleryItem) {
    try {
      openInEdit(await urlToDataUrl(item.url));
    } catch (e) {
      setGalleryError(errText(e));
    }
  }

  async function onPickFile(file: File | undefined) {
    if (!file) return;
    try {
      openInEdit((await compressImage(file)).dataUrl);
    } catch (e) {
      setEditError(e instanceof Error ? e.message : "Couldn't open that image.");
    }
  }

  function toggleOp(id: string) {
    const spec = caps?.edits.find((e) => e.id === id);
    if (!spec) return;
    setOps((cur) => (cur.some((o) => o.op === id) ? cur.filter((o) => o.op !== id) : [...cur, { op: id, amount: spec.default }]));
  }

  async function onApply() {
    if (!source || !ops.length || editBusy) return;
    setEditBusy(true);
    setEditError("");
    setEditSaved(undefined);
    try {
      const out = await applyEdits(source, ops);
      setEdited(out);
      setShowOriginal(false);
    } catch (e) {
      setEditError(errText(e));
    } finally {
      setEditBusy(false);
    }
  }

  async function saveEdited() {
    if (!edited || !user) return;
    setEditSaved("saving");
    try {
      setEditSaved(
        await saveToGallery(user.id, edited.image, {
          kind: "edit",
          width: edited.width,
          height: edited.height,
          engine: "edit",
          meta: { ops },
        }),
      );
    } catch {
      setEditSaved("failed");
    }
  }

  /* ----------------------------------------------------------- gallery -- */

  async function onDelete(item: GalleryItem) {
    if (!window.confirm("Delete this image? This can't be undone.")) return;
    try {
      await deleteFromGallery(item);
      setGallery((g) => (g ? g.filter((x) => x.id !== item.id) : g));
      setOpen(null);
    } catch (e) {
      setGalleryError(errText(e));
    }
  }

  function reuse(item: GalleryItem) {
    setPrompt(item.prompt ?? "");
    if (item.seed !== null && item.reproducible) setSeedText(String(item.seed));
    setOpen(null);
    setTab("create");
  }

  /* ------------------------------------------------------------ render -- */

  const locked = caps && !caps.allowed;

  return (
    <IonPage>
      <TopBar />
      <IonContent className="panel-page">
        <div className="studio">
          <IonSegment
            className="studio-tabs"
            value={tab}
            onIonChange={(e) => e.detail.value && setTab(e.detail.value as Tab)}
          >
            <IonSegmentButton value="create">
              <IonIcon icon={sparklesOutline} />
              <IonLabel>Create</IonLabel>
            </IonSegmentButton>
            <IonSegmentButton value="edit">
              <IonIcon icon={brushOutline} />
              <IonLabel>Edit</IonLabel>
            </IonSegmentButton>
            <IonSegmentButton value="gallery">
              <IonIcon icon={imagesOutline} />
              <IonLabel>Gallery</IonLabel>
            </IonSegmentButton>
          </IonSegment>

          {!caps && !capsError && (
            <div className="studio-center" role="status">
              <IonSpinner name="dots" /> <span>Opening the studio…</span>
            </div>
          )}
          {capsError && (
            <div className="studio-notice studio-notice--error" role="alert">
              <IonIcon icon={alertCircleOutline} />
              <span>{capsError}</span>
              <button className="studio-link" onClick={refreshCaps}>
                Try again
              </button>
            </div>
          )}

          {locked && (
            <div className="empty-state">
              <IonIcon icon={lockClosedOutline} />
              <h2>Images are part of Pro</h2>
              <p>Create images from a description, edit your own, and keep everything in one gallery.</p>
              <button className="studio-primary" onClick={() => router.push("/upgrade", "forward")}>
                See plans
              </button>
            </div>
          )}

          {caps?.allowed && tab === "create" && (
            <section aria-label="Create an image">
              <label className="studio-field">
                <span className="studio-label">Describe it</span>
                <textarea
                  value={prompt}
                  maxLength={caps.max_prompt_chars}
                  rows={3}
                  placeholder="a gold star on a black background, glowing"
                  onChange={(e) => setPrompt(e.target.value)}
                />
              </label>
              <div className="studio-row studio-scroll" aria-label="Examples">
                {caps.examples.map((ex) => (
                  <button key={ex} className="studio-chip studio-chip--btn" onClick={() => setPrompt(ex)}>
                    {ex}
                  </button>
                ))}
              </div>

              <div className="studio-controls">
                <div>
                  <span className="studio-label">Size</span>
                  <div className="studio-row">
                    {caps.sizes.map((s) => (
                      <button
                        key={s.id}
                        className={`studio-chip studio-chip--btn${s.id === sizeId ? " is-on" : ""}`}
                        aria-pressed={s.id === sizeId}
                        onClick={() => setSizeId(s.id)}
                      >
                        {s.label}
                      </button>
                    ))}
                  </div>
                </div>
                <div>
                  <span className="studio-label">How many</span>
                  <div className="studio-stepper">
                    <button aria-label="Fewer" disabled={count <= 1} onClick={() => setCount(count - 1)}>
                      <IonIcon icon={removeOutline} />
                    </button>
                    <b>{count}</b>
                    <button aria-label="More" disabled={count >= caps.max_variations} onClick={() => setCount(count + 1)}>
                      <IonIcon icon={addOutline} />
                    </button>
                  </div>
                </div>
                <label>
                  <span className="studio-label">Seed (blank = surprise me)</span>
                  <input
                    className="studio-input"
                    inputMode="numeric"
                    value={seedText}
                    placeholder="random"
                    onChange={(e) => setSeedText(e.target.value.replace(/[^0-9]/g, "").slice(0, 10))}
                  />
                </label>
              </div>

              <span className="studio-label">Look</span>
              <div className="studio-row studio-wrap">
                {caps.styles.map((s) => (
                  <button
                    key={s}
                    className={`studio-chip studio-chip--btn${styles.includes(s) ? " is-on" : ""}`}
                    aria-pressed={styles.includes(s)}
                    onClick={() => toggleStyle(s)}
                  >
                    {s}
                  </button>
                ))}
              </div>

              <div className="studio-actions">
                {busy ? (
                  <button className="studio-secondary" onClick={() => abortRef.current?.abort()}>
                    Cancel
                  </button>
                ) : (
                  <button className="studio-primary" disabled={!prompt.trim()} onClick={onGenerate}>
                    <IonIcon icon={sparklesOutline} /> Create
                  </button>
                )}
                <span className="studio-meta" aria-live="polite">
                  {busy
                    ? `Making ${progress.done} of ${progress.total}…`
                    : caps.daily_limit
                      ? `${Math.max(0, caps.daily_limit - caps.used_today)} of ${caps.daily_limit} left today`
                      : ""}
                </span>
              </div>
              {busy && <div className="studio-bar" role="progressbar" aria-valuemin={0} aria-valuemax={progress.total}
                aria-valuenow={progress.done}><i style={{ width: `${(progress.done / Math.max(1, progress.total)) * 100}%` }} /></div>}
              {error && (
                <div className="studio-notice studio-notice--error" role="alert">
                  <IonIcon icon={alertCircleOutline} />
                  <span>{error}</span>
                </div>
              )}

              <div className="studio-results">
                {cards.map((c, i) => (
                  <figure className="studio-frame" key={`${c.seed}-${i}`}>
                    <img src={c.image} alt={`Generated image ${i + 1}: ${prompt}`} width={c.width} height={c.height} />
                    <figcaption>
                      <ReadChips scene={c.scene} />
                      {c.scene?.notes.length ? <p className="studio-note">{c.scene.notes.join(" ")}</p> : null}
                      <div className="studio-caption">
                        <span>
                          {c.engine_label} · seed {c.seed}
                          {!c.reproducible && " (can't be repeated)"}
                        </span>
                        <span className="studio-state">
                          {c.saved === "saving" && <IonSpinner name="dots" />}
                          {c.saved === "failed" && "Not saved"}
                          {typeof c.saved === "object" && (
                            <>
                              <IonIcon icon={checkmarkCircleOutline} /> Saved
                            </>
                          )}
                        </span>
                      </div>
                      <div className="studio-row">
                        <button className="studio-secondary" onClick={() => saveToDevice(c.image, `zorah-${c.seed}.png`)}>
                          <IonIcon icon={downloadOutline} /> Download
                        </button>
                        <button className="studio-secondary" onClick={() => openInEdit(c.image)}>
                          <IonIcon icon={brushOutline} /> Edit
                        </button>
                      </div>
                    </figcaption>
                  </figure>
                ))}
              </div>
            </section>
          )}

          {caps?.allowed && tab === "edit" && (
            <section aria-label="Edit an image">
              <input
                ref={fileRef}
                type="file"
                accept="image/jpeg,image/png,image/webp"
                hidden
                onChange={(e) => {
                  void onPickFile(e.target.files?.[0]);
                  e.target.value = "";
                }}
              />
              {!source ? (
                <div className="empty-state">
                  <IonIcon icon={brushOutline} />
                  <h2>Pick an image to edit</h2>
                  <p>Upload a photo, or tap Edit on anything you've made.</p>
                  <button className="studio-primary" onClick={() => fileRef.current?.click()}>
                    <IonIcon icon={cloudUploadOutline} /> Choose image
                  </button>
                </div>
              ) : (
                <>
                  <figure className="studio-frame">
                    <img
                      src={edited && !showOriginal ? edited.image : source}
                      alt={edited && !showOriginal ? "Edited image" : "Original image"}
                    />
                    {edited && (
                      <button
                        className="studio-compare"
                        onPointerDown={() => setShowOriginal(true)}
                        onPointerUp={() => setShowOriginal(false)}
                        onPointerLeave={() => setShowOriginal(false)}
                        onKeyDown={(e) => e.key === " " && setShowOriginal(true)}
                        onKeyUp={() => setShowOriginal(false)}
                      >
                        {showOriginal ? "Original" : "Hold to compare"}
                      </button>
                    )}
                  </figure>

                  <span className="studio-label">Filters</span>
                  <div className="studio-row studio-scroll">
                    {caps.edits.map((e) => (
                      <button
                        key={e.id}
                        title={e.desc}
                        className={`studio-chip studio-chip--btn${ops.some((o) => o.op === e.id) ? " is-on" : ""}`}
                        aria-pressed={ops.some((o) => o.op === e.id)}
                        onClick={() => toggleOp(e.id)}
                      >
                        {e.label}
                      </button>
                    ))}
                  </div>
                  {ops.map((o) => {
                    const spec = caps.edits.find((e) => e.id === o.op)!;
                    return (
                      <label className="studio-slider" key={o.op}>
                        <span>{spec.label}</span>
                        <input
                          type="range"
                          min={spec.min}
                          max={spec.max}
                          step={0.05}
                          value={o.amount}
                          onChange={(e) =>
                            setOps((cur) => cur.map((x) => (x.op === o.op ? { ...x, amount: Number(e.target.value) } : x)))
                          }
                        />
                      </label>
                    );
                  })}

                  <div className="studio-actions">
                    <button className="studio-primary" disabled={!ops.length || editBusy} onClick={onApply}>
                      {editBusy ? <IonSpinner name="dots" /> : <IonIcon icon={brushOutline} />} Apply
                    </button>
                    <button className="studio-secondary" onClick={() => fileRef.current?.click()}>
                      <IonIcon icon={cloudUploadOutline} /> New image
                    </button>
                  </div>
                  {edited && (
                    <div className="studio-row">
                      <button className="studio-secondary" onClick={() => saveToDevice(edited.image, "zorah-edit.jpg")}>
                        <IonIcon icon={downloadOutline} /> Download
                      </button>
                      <button className="studio-secondary" disabled={editSaved === "saving" || typeof editSaved === "object"} onClick={saveEdited}>
                        {typeof editSaved === "object" ? "Saved to gallery" : editSaved === "failed" ? "Try saving again" : "Save to gallery"}
                      </button>
                      <button
                        className="studio-secondary"
                        onClick={() => {
                          setSource(edited.image);
                          setEdited(null);
                          setOps([]);
                          setEditSaved(undefined);
                        }}
                      >
                        <IonIcon icon={refreshOutline} /> Keep editing
                      </button>
                    </div>
                  )}
                  {editError && (
                    <div className="studio-notice studio-notice--error" role="alert">
                      <IonIcon icon={alertCircleOutline} />
                      <span>{editError}</span>
                    </div>
                  )}
                </>
              )}
            </section>
          )}

          {caps?.allowed && tab === "gallery" && (
            <section aria-label="Your gallery">
              {galleryError && (
                <div className="studio-notice studio-notice--error" role="alert">
                  <IonIcon icon={alertCircleOutline} />
                  <span>{galleryError}</span>
                  <button className="studio-link" onClick={loadGallery}>
                    Try again
                  </button>
                </div>
              )}
              {gallery === null && !galleryError && (
                <div className="studio-center" role="status">
                  <IonSpinner name="dots" />
                </div>
              )}
              {gallery?.length === 0 && (
                <div className="empty-state">
                  <IonIcon icon={imagesOutline} />
                  <h2>Nothing here yet</h2>
                  <p>Everything you create or edit is kept here.</p>
                </div>
              )}
              <div className="studio-grid">
                {gallery?.map((g) => (
                  <button key={g.id} className="studio-thumb" onClick={() => setOpen(g)} aria-label={g.prompt ?? "Edited image"}>
                    <img src={g.url} alt="" loading="lazy" />
                  </button>
                ))}
              </div>
            </section>
          )}
        </div>

        <IonModal isOpen={!!open} onDidDismiss={() => setOpen(null)} className="studio-modal">
          {open && (
            <div className="studio-viewer">
              <button className="studio-close" aria-label="Close" onClick={() => setOpen(null)}>
                <IonIcon icon={closeOutline} />
              </button>
              <img src={open.url} alt={open.prompt ?? "Edited image"} />
              <div className="studio-viewer-info">
                <p>{open.prompt || "Edited image"}</p>
                <span className="studio-meta">
                  {open.kind === "edit" ? "Edit" : `${open.engine ?? ""} · seed ${open.seed ?? "–"}`} ·{" "}
                  {new Date(open.created_at).toLocaleDateString()}
                </span>
                <div className="studio-row studio-wrap">
                  <button className="studio-secondary" onClick={async () => saveToDevice(await urlToDataUrl(open.url), `zorah-${open.id.slice(0, 8)}.${open.storage_path.split(".").pop()}`)}>
                    <IonIcon icon={downloadOutline} /> Download
                  </button>
                  <button className="studio-secondary" onClick={() => openGalleryInEdit(open)}>
                    <IonIcon icon={brushOutline} /> Edit
                  </button>
                  {open.kind === "generate" && (
                    <button className="studio-secondary" onClick={() => reuse(open)}>
                      <IonIcon icon={refreshOutline} /> Use again
                    </button>
                  )}
                  <button className="studio-secondary studio-danger" onClick={() => onDelete(open)}>
                    <IonIcon icon={trashOutline} /> Delete
                  </button>
                </div>
              </div>
            </div>
          )}
        </IonModal>
      </IonContent>
    </IonPage>
  );
}
