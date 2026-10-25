import { useEffect, useRef } from "react";

export type HotkeySpec = string;
export type HotkeyHandler = (event: KeyboardEvent) => void;

interface Binding {
  /** Sequence of chords, e.g. "mod+k" or "g s". */
  chords: string[][];
  handler: HotkeyHandler;
  /** Fire even while an input/textarea/contenteditable has focus. */
  allowInInput: boolean;
  /** Fire on keyup instead of keydown. */
  keyup: boolean;
}

const SEQUENCE_TIMEOUT = 1200;

function isTyping(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

function chordOf(event: KeyboardEvent): string | null {
  const key = event.key;
  if (!key || key === "Unidentified") return null;
  if (key === "Shift" || key === "Control" || key === "Alt" || key === "Meta") return null;
  const parts: string[] = [];
  if (event.metaKey || event.ctrlKey) parts.push("mod");
  if (event.altKey) parts.push("alt");
  if (event.shiftKey && key.length > 1) parts.push("shift");
  let name = key.toLowerCase();
  if (name === " ") name = "space";
  if (name === "escape") name = "esc";
  if (name === "arrowup") name = "up";
  if (name === "arrowdown") name = "down";
  if (name === "arrowleft") name = "left";
  if (name === "arrowright") name = "right";
  parts.push(name);
  return parts.join("+");
}

function parse(spec: HotkeySpec): Binding["chords"] {
  return spec
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .map((chord) => chord.split("+").map((part) => part.trim()));
}

/**
 * Global keyboard bindings with optional sequences ("g s").
 *
 * Typing targets are ignored unless the chord carries a modifier or the
 * binding opts into `allowInInput` via a trailing "!" (e.g. "esc!").
 */
export function useHotkeys(bindings: Record<string, HotkeyHandler>, enabled = true): void {
  const ref = useRef(bindings);
  ref.current = bindings;

  useEffect(() => {
    if (!enabled) return;
    let prefix: string[] = [];
    let timer: number | undefined;

    const reset = () => {
      prefix = [];
      if (timer !== undefined) window.clearTimeout(timer);
      timer = undefined;
    };

    const run = (event: KeyboardEvent, keyup: boolean) => {
      if (event.isComposing) return;
      const chord = chordOf(event);
      if (!chord) return;
      const typing = isTyping(event.target);
      const sequence = [...prefix, chord];
      let matchedPrefix = false;

      for (const [spec, handler] of Object.entries(ref.current)) {
        const allowInInput = spec.endsWith("!");
        const clean = allowInInput ? spec.slice(0, -1) : spec;
        const chords = parse(clean);
        const keyupBinding = clean.startsWith("keyup:");
        if (keyupBinding !== keyup) continue;
        const compare = keyupBinding ? parse(clean.slice(6)) : chords;

        if (compare.length !== sequence.length) {
          if (
            compare.length > sequence.length &&
            compare[sequence.length - 1]?.join("+") === chord
          ) {
            matchedPrefix = true;
          }
          continue;
        }
        if (compare.every((part, index) => part.join("+") === sequence[index])) {
          if (typing && !allowInInput && !chord.includes("mod+") && !chord.startsWith("esc")) {
            continue;
          }
          event.preventDefault();
          reset();
          handler(event);
          return;
        }
      }
      // A keyup must not consume/reset a sequence prefix: `g` is still
      // waiting for its second chord.
      if (keyup) return;
      prefix = matchedPrefix ? [...prefix, chord].slice(-3) : [];
      if (timer !== undefined) window.clearTimeout(timer);
      timer = matchedPrefix ? window.setTimeout(reset, SEQUENCE_TIMEOUT) : undefined;
    };

    const onKeyDown = (event: KeyboardEvent) => run(event, false);
    const onKeyUp = (event: KeyboardEvent) => run(event, true);
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
      reset();
    };
  }, [enabled]);
}
