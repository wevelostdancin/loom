/**
 * SSE client for `GET /sessions/{id}/events`.
 *
 * Native `EventSource` reconnects on its own but cannot say "resume after seq
 * N", cannot stop cleanly on a terminal event, and cannot report a terminal
 * close differently from a network drop. The stream is therefore read through
 * `fetch` + a small frame parser: reconnect with the last seq we actually
 * applied, stop on `done`, and back off when the server is restarting.
 */

import type { SessionEvent } from "../api/types";

export interface SseFrame {
  id: string | null;
  event: string | null;
  data: string;
  /** Server-side timestamp of the stored event (the `ts:` field). */
  ts: string | null;
}

export interface ParsedSse {
  frames: SseFrame[];
  rest: string;
}

/**
 * Split a text buffer into complete SSE frames.
 *
 * Comments (`: keep-alive`) and `retry:` lines are ignored; a frame without a
 * `data:` line carries no event and is dropped. The remainder is returned so
 * the caller can prepend the next chunk.
 */
export function parseSse(buffer: string): ParsedSse {
  const frames: SseFrame[] = [];
  const normalized = buffer.replace(/\r\n/g, "\n");
  const parts = normalized.split("\n\n");
  const rest = parts.pop() ?? "";
  for (const block of parts) {
    if (!block.trim()) continue;
    let id: string | null = null;
    let event: string | null = null;
    let ts: string | null = null;
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      const colon = line.indexOf(":");
      const field = colon === -1 ? line : line.slice(0, colon);
      const raw = colon === -1 ? "" : line.slice(colon + 1);
      const value = raw.startsWith(" ") ? raw.slice(1) : raw;
      if (field === "id") id = value;
      else if (field === "event") event = value;
      else if (field === "ts") ts = value || null;
      else if (field === "data") data.push(value);
    }
    if (data.length > 0) frames.push({ id, event, data: data.join("\n"), ts });
  }
  return { frames, rest };
}

/**
 * Parse the unterminated tail of a stream.
 *
 * A server that dies right after writing `data: {...}` (without the blank line)
 * still emitted that event; SSE dispatches the pending frame at EOF, so the
 * client must do the same or lose the last `done`/`verdict` record.
 */
export function flushSse(buffer: string): SseFrame[] {
  if (!buffer.trim()) return [];
  return parseSse(`${buffer}\n\n`).frames;
}

export interface StreamHandlers {
  onEvent: (event: SessionEvent) => void;
  onOpen?: () => void;
  onReconnect?: (attempt: number) => void;
  onClose?: (reason: "terminal" | "stopped" | "forbidden" | "error") => void;
}

const MAX_BACKOFF_MS = 10_000;

/** Decode one frame into a session event (ignores heartbeats/unknown frames). */
export function toSessionEvent(frame: SseFrame): SessionEvent | null {
  if (!frame.event) return null;
  try {
    const payload = JSON.parse(frame.data) as Record<string, unknown>;
    return {
      seq: Number(frame.id ?? 0),
      kind: frame.event,
      payload,
      // Without this the live transcript has no timestamps or step
      // durations until a reload replays the journal.
      created_at: frame.ts,
    };
  } catch {
    return null;
  }
}

/**
 * Follow a session's event stream until it is terminal or the caller stops.
 *
 * @param sessionId Session to follow.
 * @param afterSeq Resume cursor (events with `seq > afterSeq`).
 * @param handlers Callbacks; `onClose` fires exactly once.
 * @returns Stop function (aborts the request and suppresses reconnects).
 */
export function streamSession(
  sessionId: string,
  afterSeq: number,
  handlers: StreamHandlers,
): () => void {
  let cursor = afterSeq;
  let stopped = false;
  let attempt = 0;
  let controller: AbortController | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const finish = (reason: "terminal" | "stopped" | "forbidden" | "error") => {
    if (stopped && reason !== "stopped") return;
    stopped = true;
    controller?.abort();
    if (timer) clearTimeout(timer);
    handlers.onClose?.(reason);
  };

  const scheduleReconnect = () => {
    if (stopped) return;
    attempt += 1;
    handlers.onReconnect?.(attempt);
    const delay = Math.min(MAX_BACKOFF_MS, 500 * 2 ** Math.min(attempt - 1, 5));
    timer = setTimeout(() => {
      void connect();
    }, delay);
  };

  const isTerminalStatus = async (): Promise<boolean> => {
    try {
      const response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/state`, {
        credentials: "same-origin",
      });
      if (!response.ok) return false;
      const body = (await response.json()) as { status?: string };
      return ["done", "failed", "cancelled", "refused"].includes(body.status ?? "");
    } catch {
      return false;
    }
  };

  const connect = async (): Promise<void> => {
    if (stopped) return;
    controller = new AbortController();
    try {
      const response = await fetch(
        `/sessions/${encodeURIComponent(sessionId)}/events?after=${cursor}`,
        {
          credentials: "same-origin",
          headers: { Accept: "text/event-stream" },
          signal: controller.signal,
        },
      );
      if (response.status === 401 || response.status === 403) {
        finish("forbidden");
        return;
      }
      if (!response.ok || !response.body) throw new Error(`stream ${response.status}`);
      attempt = 0;
      handlers.onOpen?.();
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      const deliver = (frames: SseFrame[]): boolean => {
        for (const frame of frames) {
          const event = toSessionEvent(frame);
          if (!event) continue;
          if (event.seq > cursor) cursor = event.seq;
          handlers.onEvent(event);
          if (event.kind === "done") {
            finish("terminal");
            return true;
          }
        }
        return false;
      };
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const parsed = parseSse(buffer);
        buffer = parsed.rest;
        if (deliver(parsed.frames)) return;
      }
      buffer += decoder.decode();
      if (deliver(flushSse(buffer))) return;
      // The server closes the stream after a terminal event; anything else is
      // a restart or a proxy timeout and is worth a resume.
      if (stopped) return;
      if (await isTerminalStatus()) {
        finish("terminal");
        return;
      }
      scheduleReconnect();
    } catch (error) {
      if (stopped) return;
      if (error instanceof DOMException && error.name === "AbortError") return;
      if (await isTerminalStatus()) {
        finish("terminal");
        return;
      }
      scheduleReconnect();
    }
  };

  void connect();

  return () => finish("stopped");
}
