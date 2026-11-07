/**
 * The in-flight answer, kept out of the journal fold.
 *
 * Every token used to arrive as its own `answer_delta` frame, and the store
 * answered each one by re-folding the whole journal and rebuilding the
 * transcript — so the text landed in bursts and the tab stalled mid-answer.
 * Deltas now live in this tiny store, coalesced into one paint, and only the
 * streaming block subscribes: a token never re-renders the app.
 *
 * The cadence is three animation frames (the DSH client's choice): ~50 ms at
 * 60 Hz, so the commit rate follows the display rather than the token rate,
 * and requestAnimationFrame stops by itself in a hidden tab.
 *
 * Ephemeral by design: the settled message replaces the draft, and a stream
 * that died leaves nothing behind.
 */

import { useSyncExternalStore } from "react";

let text = "";
const listeners = new Set<() => void>();
let frame: number | null = null;

function flush(): void {
  frame = null;
  for (const listener of listeners) listener();
}

function schedule(): void {
  if (typeof globalThis.requestAnimationFrame !== "function") {
    frame = Number(globalThis.setTimeout(flush, 50));
    return;
  }
  frame = globalThis.requestAnimationFrame(() => {
    frame = globalThis.requestAnimationFrame(() => {
      frame = globalThis.requestAnimationFrame(flush);
    });
  });
}

/** Append one streamed chunk; the repaint happens at most once per 3 frames. */
export function appendDraft(delta: string): void {
  if (!delta) return;
  text += delta;
  if (frame === null) schedule();
}

/** The answer settled (or died): drop the draft and repaint once. */
export function resetDraft(): void {
  if (frame !== null) {
    if (typeof globalThis.cancelAnimationFrame === "function") {
      globalThis.cancelAnimationFrame(frame);
    } else {
      globalThis.clearTimeout(frame);
    }
    frame = null;
  }
  if (!text) return;
  text = "";
  for (const listener of listeners) listener();
}

export function getDraft(): string {
  return text;
}

export function subscribeDraft(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Subscribe one component to the growing answer. */
export function useDraft(): string {
  return useSyncExternalStore(subscribeDraft, getDraft, getDraft);
}
