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
  /**
   * Token of the event bus that served the frame (the `epoch:` field).
   *
   * Every frame carries it; a changed token means the server process
   * restarted, so the client refetches its snapshot instead of trusting the
   * view it built against the previous process (see `onEpochChange`).
   */
  epoch: string | null;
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
    let epoch: string | null = null;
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
      else if (field === "epoch") epoch = value || null;
      else if (field === "data") data.push(value);
    }
    if (data.length > 0) frames.push({ id, event, data: data.join("\n"), ts, epoch });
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

interface FrameReaderOptions {
  response: Response;
  timers: StreamTimers;
  idleTimeoutMs: number;
  isCurrent: () => boolean;
  onFrames: (frames: SseFrame[]) => void;
  onIdle: () => void;
}

/**
 * Read SSE frames until the stream ends or the connection is superseded.
 *
 * Both the session stream and the global inbox stream share this loop: any
 * byte (a frame or a keep-alive comment) resets the idle watchdog, and silence
 * for `idleTimeoutMs` hands control back to `onIdle` so the caller can abort
 * and resume from its cursor.
 */
async function readSseFrames(options: FrameReaderOptions): Promise<void> {
  const { response, timers, idleTimeoutMs, isCurrent, onFrames, onIdle } = options;
  const body = response.body;
  if (!body) return;
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let idle: unknown = null;
  const clearIdle = (): void => {
    if (idle !== null) timers.clear(idle);
    idle = null;
  };
  try {
    for (;;) {
      if (idle !== null) timers.clear(idle);
      idle = timers.set(() => {
        idle = null;
        if (isCurrent()) onIdle();
      }, idleTimeoutMs);
      const { value, done } = await reader.read();
      clearIdle();
      if (!isCurrent()) return;
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parsed = parseSse(buffer);
      buffer = parsed.rest;
      onFrames(parsed.frames);
    }
    buffer += decoder.decode();
    onFrames(flushSse(buffer));
  } finally {
    clearIdle();
  }
}

export interface StreamHandlers {
  /** One event at a time; used when `onEvents` is absent. */
  onEvent?: (event: SessionEvent) => void;
  /** A whole read's worth of frames, in order: one store update per batch. */
  onEvents?: (events: SessionEvent[]) => void;
  onOpen?: () => void;
  onReconnect?: (attempt: number) => void;
  /**
   * The bus token changed: the server restarted and the view built against the
   * previous process may be stale (the journal survives, the in-memory run
   * state does not). The caller refetches its snapshot.
   */
  onEpochChange?: (epoch: string) => void;
  onClose?: (reason: "terminal" | "stopped" | "forbidden" | "error") => void;
}

/** Timer seam so a test can drive the watchdog without real waits. */
export interface StreamTimers {
  set: (callback: () => void, ms: number) => unknown;
  clear: (handle: unknown) => void;
}

export interface StreamOptions {
  /** Silence (no frame, no keep-alive) after which the link is presumed dead. */
  idleTimeoutMs?: number;
  /** Timer implementation; defaults to the global setTimeout/clearTimeout. */
  timers?: StreamTimers;
}

const MAX_BACKOFF_MS = 10_000;

/** The server comments every ~15 s; 45 s of silence means the link is gone. */
export const STREAM_IDLE_TIMEOUT_MS = 45_000;

const defaultTimers: StreamTimers = {
  set: (callback, ms) => setTimeout(callback, ms),
  clear: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
};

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
 * A `done` frame ends a turn, not necessarily the session: a goal round or a
 * background wake can revive it. The close is therefore verified against
 * `/sessions/{id}/state` and resumed from the last applied seq while the
 * session is alive. A silent link (no frame, no keep-alive) is treated as dead
 * after `idleTimeoutMs` and reconnected the same way.
 *
 * @param sessionId Session to follow.
 * @param afterSeq Resume cursor (events with `seq > afterSeq`).
 * @param handlers Callbacks; `onClose` fires exactly once.
 * @param options Watchdog timing and an injectable timer for tests.
 * @returns Stop function (aborts the request and suppresses reconnects).
 */
export function streamSession(
  sessionId: string,
  afterSeq: number,
  handlers: StreamHandlers,
  options: StreamOptions = {},
): () => void {
  const timers = options.timers ?? defaultTimers;
  const idleTimeoutMs = options.idleTimeoutMs ?? STREAM_IDLE_TIMEOUT_MS;
  let cursor = afterSeq;
  let stopped = false;
  let attempt = 0;
  // Bus token of the last frame seen: a change means a server restart.
  let epoch: string | null = null;
  // Every connection owns a token: a watchdog that drops a stalled reader must
  // not let the stale read deliver frames after the resume started.
  let connection = 0;
  let controller: AbortController | null = null;
  let timer: unknown = null;

  const finish = (reason: "terminal" | "stopped" | "forbidden" | "error") => {
    // Exactly once: a stop() on an already-closed stream must not fire a
    // second onClose (the caller would refetch everything for nothing).
    if (stopped) return;
    stopped = true;
    controller?.abort();
    if (timer !== null) timers.clear(timer);
    timer = null;
    handlers.onClose?.(reason);
  };

  const scheduleReconnect = () => {
    if (stopped || timer !== null) return;
    attempt += 1;
    handlers.onReconnect?.(attempt);
    const delay = Math.min(MAX_BACKOFF_MS, 500 * 2 ** Math.min(attempt - 1, 5));
    timer = timers.set(() => {
      timer = null;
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
    const id = ++connection;
    const current = (): boolean => !stopped && id === connection;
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
      if (!current()) return;
      if (response.status === 401 || response.status === 403) {
        finish("forbidden");
        return;
      }
      if (!response.ok || !response.body) throw new Error(`stream ${response.status}`);
      attempt = 0;
      handlers.onOpen?.();
      const deliver = (frames: SseFrame[]): void => {
        const events: SessionEvent[] = [];
        for (const frame of frames) {
          // A new bus token means the server restarted under this stream. The
          // journal is durable, so the frames stay usable; the caller refetches
          // the snapshot the in-memory process can no longer vouch for.
          if (frame.epoch !== null && frame.epoch !== epoch) {
            const restarted = epoch !== null;
            epoch = frame.epoch;
            if (restarted) handlers.onEpochChange?.(frame.epoch);
          }
          const event = toSessionEvent(frame);
          if (!event) continue;
          if (event.seq > cursor) cursor = event.seq;
          events.push(event);
        }
        if (events.length === 0) return;
        if (handlers.onEvents) handlers.onEvents(events);
        else for (const event of events) handlers.onEvent?.(event);
      };
      await readSseFrames({
        response,
        timers,
        idleTimeoutMs,
        isCurrent: current,
        onFrames: deliver,
        onIdle: () => {
          // The reader may never settle: drop it and resume from the cursor.
          connection += 1;
          controller?.abort();
          scheduleReconnect();
        },
      });
      if (!current()) return;
      // The server closes the stream after a terminal event; a close is only
      // the end of the session when the server says so.
      if (await isTerminalStatus()) {
        finish("terminal");
        return;
      }
      if (!current()) return;
      scheduleReconnect();
    } catch (error) {
      if (!current()) return;
      if (error instanceof DOMException && error.name === "AbortError") return;
      if (await isTerminalStatus()) {
        finish("terminal");
        return;
      }
      if (!current()) return;
      scheduleReconnect();
    }
  };

  void connect();

  return () => finish("stopped");
}

/**
 * Follow the cross-session inbox stream until the caller stops it.
 *
 * The badge used to poll every 20 s, so a paused gate surfaced up to 20 s
 * late. This stream carries only the four kinds that change the badge; a
 * dropped connection reconnects with backoff, and the caller refetches the
 * inbox on every frame instead of replaying a journal it never opened.
 *
 * @param onEvent Called for every complete frame (keep-alives are dropped by
 *   the parser).
 * @returns Stop function (aborts the request and suppresses reconnects).
 */
export interface GlobalStreamOptions {
  /** Silence after which the link is presumed dead. */
  idleTimeoutMs?: number;
  /** Timer implementation; defaults to the global setTimeout/clearTimeout. */
  timers?: StreamTimers;
  /** 401/403 from the stream: the browser session expired. */
  onForbidden?: () => void;
}

export function streamGlobal(
  onEvent: (frame: SseFrame) => void,
  options: GlobalStreamOptions = {},
): () => void {
  const timers = options.timers ?? defaultTimers;
  const idleTimeoutMs = options.idleTimeoutMs ?? STREAM_IDLE_TIMEOUT_MS;
  let stopped = false;
  let attempt = 0;
  let controller: AbortController | null = null;
  let timer: unknown = null;
  let connection = 0;

  const schedule = () => {
    if (stopped || timer !== null) return;
    attempt += 1;
    const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** Math.min(attempt - 1, 4));
    timer = timers.set(() => {
      timer = null;
      void connect();
    }, delay);
  };

  const connect = async (): Promise<void> => {
    if (stopped) return;
    const id = ++connection;
    const current = (): boolean => !stopped && id === connection;
    controller = new AbortController();
    try {
      const response = await fetch("/events/global", {
        credentials: "same-origin",
        signal: controller.signal,
        headers: { Accept: "text/event-stream" },
      });
      if (!current()) return;
      if (response.status === 401 || response.status === 403) {
        stopped = true;
        controller?.abort();
        options.onForbidden?.();
        return;
      }
      if (!response.ok || !response.body) {
        schedule();
        return;
      }
      attempt = 0;
      await readSseFrames({
        response,
        timers,
        idleTimeoutMs,
        isCurrent: current,
        onFrames: (frames) => {
          for (const frame of frames) onEvent(frame);
        },
        onIdle: () => {
          connection += 1;
          controller?.abort();
          schedule();
        },
      });
      if (!current()) return;
      schedule();
    } catch {
      if (!current()) return;
      schedule();
    }
  };

  void connect();
  return () => {
    stopped = true;
    controller?.abort();
    if (timer !== null) timers.clear(timer);
  };
}
