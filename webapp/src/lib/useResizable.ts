import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from "react";
import { useCallback, useEffect, useRef } from "react";

interface Options {
  value: number;
  min: number;
  max: number;
  onChange: (value: number, committed: boolean) => void;
  /** Direction of growth relative to pointer movement. */
  invert?: boolean;
}

/**
 * Pointer + keyboard resize for a vertical separator.
 *
 * Returns props to spread on the separator element. Arrow keys move by 8px,
 * Home/End jump to min/max, and every change reports `committed=false` while
 * dragging so the caller can decide when to persist.
 */
export function useResizable({ value, min, max, onChange, invert = false }: Options) {
  const dragging = useRef(false);
  const disposeRef = useRef<(() => void) | null>(null);
  const latest = useRef(value);
  latest.current = value;

  const clamp = useCallback((next: number) => Math.min(max, Math.max(min, next)), [max, min]);

  const onPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      if (event.button !== 0) return;
      event.preventDefault();
      dragging.current = true;
      const startX = event.clientX;
      const startValue = latest.current;
      const target = event.currentTarget;
      target.setPointerCapture?.(event.pointerId);
      document.body.dataset.resizing = "true";

      const move = (moveEvent: PointerEvent) => {
        const delta = (moveEvent.clientX - startX) * (invert ? -1 : 1);
        onChange(clamp(startValue + delta), false);
      };
      const dispose = () => {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        window.removeEventListener("pointercancel", up);
        disposeRef.current = null;
      };
      const up = () => {
        dragging.current = false;
        delete document.body.dataset.resizing;
        dispose();
        onChange(clamp(latest.current), true);
      };
      disposeRef.current = dispose;
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
      window.addEventListener("pointercancel", up);
    },
    [clamp, invert, onChange],
  );

  const onKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLElement>) => {
      const step = event.shiftKey ? 32 : 8;
      const direction = invert ? -1 : 1;
      let next: number | null = null;
      if (event.key === "ArrowLeft") next = latest.current - step * direction;
      else if (event.key === "ArrowRight") next = latest.current + step * direction;
      else if (event.key === "Home") next = min;
      else if (event.key === "End") next = max;
      if (next === null) return;
      event.preventDefault();
      onChange(clamp(next), true);
    },
    [clamp, invert, max, min, onChange],
  );

  useEffect(() => {
    return () => {
      disposeRef.current?.();
      delete document.body.dataset.resizing;
    };
  }, []);

  return {
    role: "separator" as const,
    "aria-orientation": "vertical" as const,
    "aria-valuemin": min,
    "aria-valuemax": max,
    "aria-valuenow": Math.round(value),
    tabIndex: 0,
    onPointerDown,
    onKeyDown,
  };
}
