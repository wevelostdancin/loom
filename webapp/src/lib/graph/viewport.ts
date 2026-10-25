/**
 * Graph viewport math + the tiny React binding the canvas uses.
 *
 * Everything except `useGraphViewport` is pure, which keeps cursor-anchored
 * zoom, clamping and fit testable in a node environment. The hook only wires
 * those functions to state, auto-fit-until-gesture and sessionStorage.
 */

import { useCallback, useEffect, useRef, useState } from "react";

export const MIN_SCALE = 0.4;
export const MAX_SCALE = 2;
/** Fit shares the zoom floor: an oversized graph shrinks rather than clips. */
export const FIT_MIN_SCALE = MIN_SCALE;
/** Fit never zooms in more than this — a two-node graph would look absurd. */
export const FIT_MAX_SCALE = 1.15;
export const FIT_PADDING = 12;
export const ZOOM_STEP = 1.2;

export interface ViewportState {
  scale: number;
  tx: number;
  ty: number;
}

export interface Point {
  x: number;
  y: number;
}

export interface Size {
  width: number;
  height: number;
}

export interface Bounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Subset of `Storage` we need; injected in tests. */
export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export const IDENTITY: ViewportState = { scale: 1, tx: 0, ty: 0 };
export const VIEWPORT_STORAGE_PREFIX = "loom.graph.viewport";

export function clamp(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  return Math.min(max, Math.max(min, value));
}

export function clampScale(scale: number): number {
  return clamp(scale, MIN_SCALE, MAX_SCALE);
}

/** Content coordinate currently under a viewport point. */
export function contentPoint(state: ViewportState, point: Point): Point {
  return {
    x: (point.x - state.tx) / state.scale,
    y: (point.y - state.ty) / state.scale,
  };
}

/**
 * Zoom by `factor`, keeping the content point under `point` exactly in place.
 * Returns the previous state when the clamp makes the gesture a no-op, so the
 * caller can skip a re-render.
 */
export function zoomAtPoint(state: ViewportState, point: Point, factor: number): ViewportState {
  if (!Number.isFinite(factor) || factor <= 0) return state;
  const nextScale = clampScale(state.scale * factor);
  if (nextScale === state.scale) return state;
  const anchor = contentPoint(state, point);
  return {
    scale: nextScale,
    tx: point.x - anchor.x * nextScale,
    ty: point.y - anchor.y * nextScale,
  };
}

export function zoomAtCenter(state: ViewportState, area: Size, factor: number): ViewportState {
  return zoomAtPoint(state, { x: area.width / 2, y: area.height / 2 }, factor);
}

export function panBy(state: ViewportState, dx: number, dy: number): ViewportState {
  if (!Number.isFinite(dx) || !Number.isFinite(dy) || (dx === 0 && dy === 0)) return state;
  return { ...state, tx: state.tx + dx, ty: state.ty + dy };
}

/**
 * Fit a content box into a viewport area, with padding. Scale is clamped to
 * MIN_SCALE–FIT_MAX_SCALE; centring uses the *clamped* scale so the result stays
 * centred even when the content is tiny.
 */
export function fitTo(bounds: Bounds, area: Size, padding = FIT_PADDING): ViewportState {
  const width = Math.max(0, Number.isFinite(bounds.width) ? bounds.width : 0);
  const height = Math.max(0, Number.isFinite(bounds.height) ? bounds.height : 0);
  const availableWidth = Math.max(1, area.width - padding * 2);
  const availableHeight = Math.max(1, area.height - padding * 2);
  const raw = Math.min(
    width > 0 ? availableWidth / width : Number.POSITIVE_INFINITY,
    height > 0 ? availableHeight / height : Number.POSITIVE_INFINITY,
  );
  const scale = clamp(Number.isFinite(raw) ? raw : 1, FIT_MIN_SCALE, FIT_MAX_SCALE);
  return {
    scale,
    tx: (area.width - width * scale) / 2 - bounds.x * scale,
    ty: (area.height - height * scale) / 2 - bounds.y * scale,
  };
}

/** Centre a content point in the viewport at a given scale. */
export function centerOnPoint(point: Point, area: Size, scale: number): ViewportState {
  const next = clampScale(scale);
  return {
    scale: next,
    tx: area.width / 2 - point.x * next,
    ty: area.height / 2 - point.y * next,
  };
}

export function viewportTransform(state: ViewportState): string {
  return `translate(${state.tx}px, ${state.ty}px) scale(${state.scale})`;
}

/**
 * Map one keyboard key to a viewport change. Returns null for keys we do not
 * own, so other handlers (the tree's arrows) keep working.
 */
export function keyboardViewport(
  state: ViewportState,
  key: string,
  context: { area: Size; bounds: Bounds },
): ViewportState | null {
  const { area, bounds } = context;
  switch (key) {
    case "+":
    case "=":
      return zoomAtCenter(state, area, ZOOM_STEP);
    case "-":
    case "_":
      return zoomAtCenter(state, area, 1 / ZOOM_STEP);
    case "0":
      return { ...IDENTITY };
    case "f":
    case "F":
      return fitTo(bounds, area);
    default:
      return null;
  }
}

// ---- persistence -------------------------------------------------------

export function viewportStorageKey(sessionKey: string | null | undefined): string | null {
  if (!sessionKey) return null;
  return `${VIEWPORT_STORAGE_PREFIX}.${sessionKey}`;
}

export function sanitizeViewport(value: unknown): ViewportState | null {
  if (!value || typeof value !== "object") return null;
  const candidate = value as Partial<ViewportState>;
  const { scale, tx, ty } = candidate;
  if (typeof scale !== "number" || typeof tx !== "number" || typeof ty !== "number") return null;
  if (![scale, tx, ty].every(Number.isFinite)) return null;
  if (scale < MIN_SCALE || scale > MAX_SCALE) return null;
  return { scale, tx, ty };
}

function defaultStorage(): StorageLike | null {
  try {
    if (typeof window === "undefined" || !window.sessionStorage) return null;
    return window.sessionStorage;
  } catch {
    // Safari private mode throws on access.
    return null;
  }
}

export function readStoredViewport(
  key: string | null,
  storage: StorageLike | null = defaultStorage(),
): ViewportState | null {
  if (!key || !storage) return null;
  try {
    const raw = storage.getItem(key);
    if (!raw) return null;
    return sanitizeViewport(JSON.parse(raw));
  } catch {
    return null;
  }
}

export function writeStoredViewport(
  key: string | null,
  state: ViewportState,
  storage: StorageLike | null = defaultStorage(),
): void {
  if (!key || !storage) return;
  try {
    storage.setItem(key, JSON.stringify(state));
  } catch {
    // Quota / disabled storage is not worth surfacing to the user.
  }
}

// ---- hook --------------------------------------------------------------

export interface GraphViewportArgs {
  /** Laid-out content size (from `layoutRunGraph`). */
  content: Size;
  /** Measured viewport size. */
  area: Size;
  sessionKey?: string | null;
  /** Defaults to true: fit until the first user wheel / pan / zoom. */
  autoFit?: boolean;
}

export interface GraphViewport {
  state: ViewportState;
  scale: number;
  transform: string;
  /** True while auto-fit still owns the viewport (no user gesture yet). */
  autoFitActive: boolean;
  gestured: boolean;
  setState(state: ViewportState): void;
  gesture(): void;
  zoomAt(point: Point, factor: number): void;
  zoomBy(factor: number): void;
  panBy(dx: number, dy: number): void;
  fit(): void;
  reset(): void;
  /** Programmatic glide; `duration` 0 is instant (also under reduced motion). */
  animateTo(target: ViewportState, duration?: number): void;
}

export function useGraphViewport({
  content,
  area,
  sessionKey = null,
  autoFit = true,
}: GraphViewportArgs): GraphViewport {
  const storageKey = viewportStorageKey(sessionKey);
  const restoredRef = useRef<ViewportState | null | undefined>(undefined);
  if (restoredRef.current === undefined) {
    restoredRef.current = readStoredViewport(storageKey);
  }
  const [state, setState] = useState<ViewportState>(restoredRef.current ?? IDENTITY);
  const [gestured, setGestured] = useState(restoredRef.current !== null);
  const currentRef = useRef(state);
  currentRef.current = state;
  const frameRef = useRef<number | null>(null);
  const previousKey = useRef(storageKey);
  // A session switch replaces state in an effect; without this guard the very
  // same commit would persist the *old* viewport under the *new* session key.
  const skipPersist = useRef(false);

  // A different session gets its own persisted viewport.
  useEffect(() => {
    if (previousKey.current === storageKey) return;
    previousKey.current = storageKey;
    skipPersist.current = true;
    const stored = readStoredViewport(storageKey);
    setState(stored ?? IDENTITY);
    setGestured(stored !== null);
  }, [storageKey]);

  // Auto-fit until the first gesture — and refit while new nodes arrive.
  useEffect(() => {
    if (!autoFit || gestured) return;
    if (area.width <= 0 || area.height <= 0 || content.width <= 0 || content.height <= 0) return;
    setState(fitTo({ x: 0, y: 0, width: content.width, height: content.height }, area));
  }, [autoFit, gestured, content.width, content.height, area.width, area.height]);

  // Persist only after the user took over, so auto-fit never pins a stale view.
  useEffect(() => {
    if (skipPersist.current) {
      skipPersist.current = false;
      return;
    }
    if (!gestured) return;
    writeStoredViewport(storageKey, state);
  }, [gestured, state, storageKey]);

  const cancelAnimation = useCallback(() => {
    if (frameRef.current !== null) {
      cancelAnimationFrame(frameRef.current);
      frameRef.current = null;
    }
  }, []);

  useEffect(() => cancelAnimation, [cancelAnimation]);

  const gesture = useCallback(() => setGestured(true), []);

  const setViewport = useCallback((next: ViewportState) => setState(next), []);

  const zoomAt = useCallback((point: Point, factor: number) => {
    setGestured(true);
    setState((previous) => zoomAtPoint(previous, point, factor));
  }, []);

  const zoomBy = useCallback(
    (factor: number) => {
      setGestured(true);
      setState((previous) => zoomAtCenter(previous, area, factor));
    },
    [area],
  );

  const panViewport = useCallback((dx: number, dy: number) => {
    setGestured(true);
    setState((previous) => panBy(previous, dx, dy));
  }, []);

  const fit = useCallback(() => {
    setGestured(true);
    setState(fitTo({ x: 0, y: 0, width: content.width, height: content.height }, area));
  }, [area, content.height, content.width]);

  const reset = useCallback(() => {
    setGestured(true);
    setState({ ...IDENTITY });
  }, []);

  const animateTo = useCallback(
    (target: ViewportState, duration = 220) => {
      cancelAnimation();
      const reduced =
        typeof window !== "undefined" &&
        typeof window.matchMedia === "function" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (duration <= 0 || reduced) {
        setState(target);
        return;
      }
      const from = currentRef.current;
      const startedAt = performance.now();
      const step = (now: number) => {
        const progress = clamp((now - startedAt) / duration, 0, 1);
        // ease-out cubic: cubic-bezier(.2, .8, .2, 1) is close enough and cheap.
        const eased = 1 - (1 - progress) ** 3;
        setState({
          scale: from.scale + (target.scale - from.scale) * eased,
          tx: from.tx + (target.tx - from.tx) * eased,
          ty: from.ty + (target.ty - from.ty) * eased,
        });
        if (progress < 1) {
          frameRef.current = requestAnimationFrame(step);
        } else {
          frameRef.current = null;
        }
      };
      frameRef.current = requestAnimationFrame(step);
    },
    [cancelAnimation],
  );

  return {
    state,
    scale: state.scale,
    transform: viewportTransform(state),
    autoFitActive: autoFit && !gestured,
    gestured,
    setState: setViewport,
    gesture,
    zoomAt,
    zoomBy,
    panBy: panViewport,
    fit,
    reset,
    animateTo,
  };
}
