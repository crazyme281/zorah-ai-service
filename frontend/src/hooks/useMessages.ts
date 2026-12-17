import { useCallback, useEffect, useRef, useState } from "react";
import { supabase } from "../lib/supabase";
import { streamAIBackend, fetchSuggestions, type OutboundMessage, type ContentBlock } from "../lib/aiBackend";
import type { Attachment } from "../lib/attachments";
import { detectImageRequest } from "../lib/imageIntent";
import { generate as generateImage, saveToGallery, StudioError } from "../lib/imageStudio";
import type { Tables } from "../lib/database.types";

type Row = Tables<"messages">;

/**
 * A message as the UI sees it. `attachments` comes from the jsonb column of
 * the same name; `pending` marks a locally-rendered row that hasn't been
 * confirmed by the database yet, and `streaming` marks the assistant row
 * currently being filled in token by token.
 */
export interface ChatMessage {
  id: string;
  role: string;
  content: string;
  created_at: string;
  attachments: Attachment[];
  pending?: boolean;
  streaming?: boolean;
  failed?: boolean;
  /** Follow-up chips shown under this message once it's finished
   * streaming — undefined while unfetched/loading, [] if none came back. */
  suggestions?: string[];
}

function toChatMessage(row: Row & { attachments?: unknown }): ChatMessage {
  return {
    id: row.id,
    role: row.role,
    content: row.content,
    created_at: row.created_at,
    attachments: Array.isArray(row.attachments) ? (row.attachments as Attachment[]) : [],
  };
}

/** Build the multimodal payload the backend expects. */
function toOutbound(messages: ChatMessage[]): OutboundMessage[] {
  return messages.map((m) => {
    const blocks: ContentBlock[] = [];
    // Only the user's own images go to the model; a picture the assistant made is
    // not something to send back as an assistant image (providers reject that).
    for (const att of m.role === "user" ? m.attachments : []) {
      // Prefer the stored URL; fall back to the inline data URL when the
      // storage bucket isn't set up yet.
      const url = att.url || att.dataUrl;
      if (url) blocks.push({ type: "image_url", image_url: { url } });
    }
    if (m.content.trim()) blocks.push({ type: "text", text: m.content });
    // Never send an empty block list — some providers reject it outright.
    if (blocks.length === 0) blocks.push({ type: "text", text: "" });
    return { role: m.role, content: blocks };
  });
}

export function useMessages(conversationId: string | null) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loading, setLoading] = useState(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  // Mirrors `sending` for refresh() to check synchronously — refresh is a
  // useCallback keyed only on conversationId, and adding `sending` to its
  // own dependency array would just reintroduce the same race from a
  // different angle (a new refresh firing every time sending flips).
  const sendingRef = useRef(false);

  const refresh = useCallback(async () => {
    if (!conversationId) {
      setMessages([]);
      return;
    }
    setLoading(true);
    const { data, error: dbError } = await supabase
      .from("messages")
      .select("*")
      .eq("conversation_id", conversationId)
      .order("created_at", { ascending: true });
    // A send can start right after this fetch begins and finish before
    // it resolves — landing here afterward would wipe out the in-flight
    // optimistic message and streaming reply with what was a genuinely
    // empty, now-stale snapshot. This is exactly what caused the first
    // message in a brand-new chat to vanish: refresh() finding zero rows
    // for the just-created conversation and clobbering the send that was
    // already under way. The send's own state updates are the source of
    // truth while one is active, not this fetch.
    if (!dbError && data && !sendingRef.current) setMessages(data.map(toChatMessage));
    setLoading(false);
  }, [conversationId]);

  useEffect(() => {
    refresh();
    // Cancel any in-flight generation when switching chats.
    return () => abortRef.current?.abort();
  }, [refresh]);

  /** Let the user kill a long generation instead of waiting it out. */
  const stopGenerating = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    sendingRef.current = false;
    setSending(false);
    setMessages((prev) =>
      prev.map((m) => (m.streaming ? { ...m, streaming: false, pending: false } : m)),
    );
  }, []);

  async function sendMessage(content: string, attachments: Attachment[] = []) {
    if (!conversationId) return;
    if (!content.trim() && attachments.length === 0) return;

    sendingRef.current = true;
    setSending(true);
    setError(null);

    const localId = crypto.randomUUID();
    const assistantId = crypto.randomUUID();

    // Render the user's message immediately — waiting on the insert round
    // trip is what made the old flow feel unresponsive.
    const optimistic: ChatMessage = {
      id: localId,
      role: "user",
      content,
      created_at: new Date().toISOString(),
      attachments,
      pending: true,
    };
    const history = [...messages, optimistic];
    setMessages([...history, {
      id: assistantId,
      role: "assistant",
      content: "",
      created_at: new Date().toISOString(),
      attachments: [],
      streaming: true,
    }]);

    // Strip the transient data URLs before persisting — they'd bloat the row
    // and the storage URL is the durable reference.
    const storedAttachments = attachments.map(({ dataUrl: _drop, ...rest }) => rest);

    // "create a picture of a car": a text model can only answer with ASCII art, so
    // these go to the image engine and come back as a real PNG attachment.
    async function replyWithPicture(prompt: string, signal: AbortSignal) {
      setMessages((prev) =>
        prev.map((m) => (m.id === assistantId ? { ...m, content: "Creating your picture…" } : m)),
      );
      let reply = "";
      let shown: Attachment[] = [];
      let persisted: Attachment[] = [];
      try {
        const job = await generateImage(
          { prompt, width: 512, height: 512, seed: null, n: 1, styles: [], strict: true },
          () => undefined,
          signal,
        );
        const img = job.results[0];
        if (!img) throw new StudioError("I couldn't create that picture. Please try again.");
        const uid = (await supabase.auth.getSession()).data.session?.user.id;
        let url = "";
        if (uid) {
          try {
            url = (
              await saveToGallery(uid, img.image, {
                kind: "generate",
                prompt,
                seed: img.seed,
                engine: img.engine,
                model_version: img.model_version,
                reproducible: img.reproducible,
                width: img.width,
                height: img.height,
                meta: { scene: img.scene, from: "chat" },
              })
            ).url;
          } catch {
            /* still shown below, just not saved */
          }
        }
        const att: Attachment = {
          type: "image",
          imageId: crypto.randomUUID(),
          url,
          mime: "image/png",
          width: img.width,
          height: img.height,
          bytes: 0,
          name: "picture.png",
        };
        shown = [{ ...att, dataUrl: img.image }];
        persisted = url ? [att] : [];
        reply = "Here's your picture.";
        const ignored = img.scene?.ignored ?? [];
        if (ignored.length) reply += ` I didn't recognise: ${ignored.join(", ")}.`;
        if (!url) reply += " I couldn't save it to your gallery, so save it before you leave this chat.";
      } catch (e) {
        if (signal.aborted) throw e;
        reply = e instanceof StudioError ? e.message : "I couldn't create that picture. Please try again.";
        if (e instanceof StudioError && e.status === 403) reply += " You can see the plans under Upgrade.";
      }
      const { data: aiMsg } = await supabase
        .from("messages")
        .insert({ conversation_id: conversationId, role: "assistant", content: reply, attachments: persisted } as never)
        .select()
        .single();
      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantId
            ? { ...(aiMsg ? toChatMessage(aiMsg as Row) : { ...m, content: reply, streaming: false }), attachments: shown }
            : m,
        ),
      );
    }

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const { data: userMsg } = await supabase
        .from("messages")
        .insert({
          conversation_id: conversationId,
          role: "user",
          content,
          attachments: storedAttachments,
        } as never)
        .select()
        .single();

      if (userMsg) {
        const saved = toChatMessage(userMsg as Row);
        setMessages((prev) =>
          prev.map((m) => (m.id === localId ? { ...saved, attachments } : m)),
        );
      }

      // First user message in a fresh chat becomes its title, so the sidebar
      // doesn't just show "New Chat" forever.
      if (messages.length === 0) {
        const basis = content.trim() || "Image";
        const title = basis.length > 48 ? `${basis.slice(0, 48)}…` : basis;
        await supabase.from("conversations").update({ title }).eq("id", conversationId);
      }

      const pictureRequest = attachments.length === 0 ? detectImageRequest(content) : null;
      if (pictureRequest) {
        await replyWithPicture(pictureRequest, controller.signal);
        return;
      }

      let streamed = "";
      const result = await streamAIBackend(
        toOutbound(history),
        conversationId,
        (delta) => {
          streamed += delta;
          setMessages((prev) =>
            prev.map((m) => (m.id === assistantId ? { ...m, content: streamed } : m)),
          );
        },
        controller.signal,
      );

      const { data: aiMsg } = await supabase
        .from("messages")
        .insert({
          conversation_id: conversationId,
          role: "assistant",
          content: result.reply,
        })
        .select()
        .single();

      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantId
            ? aiMsg
              ? toChatMessage(aiMsg as Row)
              : { ...m, content: result.reply, streaming: false }
            : m,
        ),
      );

      // Best-effort — resolves after the fact, never blocks the reply
      // itself from finishing or being marked done.
      fetchSuggestions(content, result.reply).then((suggestions) => {
        setMessages((prev) =>
          prev.map((m) => (m.id === assistantId ? { ...m, suggestions } : m)),
        );
      });
    } catch (e) {
      if (controller.signal.aborted) return;
      setError(
        e instanceof Error && /Failed to fetch/i.test(e.message)
          ? "Couldn't reach the AI backend. Check it's running and VITE_AI_BACKEND_URL is set."
          : "Something went wrong generating that reply.",
      );
      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantId ? { ...m, streaming: false, failed: true } : m,
        ),
      );
    } finally {
      abortRef.current = null;
      sendingRef.current = false;
      setSending(false);
    }
  }

  return { messages, loading, sending, error, setError, sendMessage, stopGenerating, refresh };
}