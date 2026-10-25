import { describe, expect, it } from "vitest";

import {
  FIT_MAX_SCALE,
  FIT_MIN_SCALE,
  FIT_PADDING,
  IDENTITY,
  MAX_SCALE,
  MIN_SCALE,
  type StorageLike,
  type ViewportState,
  centerOnPoint,
  clampScale,
  contentPoint,
  fitTo,
  keyboardViewport,
  panBy,
  readStoredViewport,
  sanitizeViewport,
  viewportStorageKey,
  viewportTransform,
  writeStoredViewport,
  zoomAtCenter,
  zoomAtPoint,
} from "./viewport";

const AREA = { width: 800, height: 600 };

function fakeStorage(
  initial: Record<string, string> = {},
): StorageLike & { data: Map<string, string> } {
  const data = new Map(Object.entries(initial));
  return {
    data,
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => void data.set(key, value),
    removeItem: (key) => void data.delete(key),
  };
}

function expectPointClose(actual: { x: number; y: number }, expected: { x: number; y: number }) {
  expect(actual.x).toBeCloseTo(expected.x, 6);
  expect(actual.y).toBeCloseTo(expected.y, 6);
}

describe("viewport math", () => {
  it("keeps the content point under the cursor invariant", () => {
    const cases: { state: ViewportState; point: { x: number; y: number }; factor: number }[] = [
      { state: IDENTITY, point: { x: 200, y: 150 }, factor: 1.3 },
      { state: IDENTITY, point: { x: 640, y: 40 }, factor: 0.8 },
      { state: { scale: 0.9, tx: -120, ty: -64 }, point: { x: 123, y: 456 }, factor: 1.6 },
      { state: { scale: 1.7, tx: 40, ty: 12 }, point: { x: 780, y: 590 }, factor: 0.5 },
      { state: { scale: 0.55, tx: 300, ty: -200 }, point: { x: 400, y: 300 }, factor: 1.11 },
    ];
    for (const { state, point, factor } of cases) {
      const before = contentPoint(state, point);
      const after = zoomAtPoint(state, point, factor);
      expectPointClose(contentPoint(after, point), before);
      expect(after.scale).toBeGreaterThanOrEqual(MIN_SCALE);
      expect(after.scale).toBeLessThanOrEqual(MAX_SCALE);
    }
  });

  it("clamps zoom and treats out-of-range gestures as no-ops", () => {
    const atMax: ViewportState = { scale: MAX_SCALE, tx: 10, ty: 20 };
    expect(zoomAtPoint(atMax, { x: 0, y: 0 }, 2)).toBe(atMax);
    const atMin: ViewportState = { scale: MIN_SCALE, tx: 10, ty: 20 };
    expect(zoomAtPoint(atMin, { x: 0, y: 0 }, 0.5)).toBe(atMin);
    expect(zoomAtPoint(IDENTITY, { x: 0, y: 0 }, 100).scale).toBe(MAX_SCALE);
    expect(zoomAtPoint(IDENTITY, { x: 0, y: 0 }, 0.001).scale).toBe(MIN_SCALE);
    expect(zoomAtPoint(IDENTITY, { x: 0, y: 0 }, 0)).toBe(IDENTITY);
    expect(zoomAtPoint(IDENTITY, { x: 0, y: 0 }, Number.NaN)).toBe(IDENTITY);
    expect(clampScale(5)).toBe(MAX_SCALE);
    expect(clampScale(0.1)).toBe(MIN_SCALE);
  });

  it("pans without changing scale", () => {
    const state = { scale: 1.2, tx: 5, ty: 5 };
    expect(panBy(state, 10, -4)).toEqual({ scale: 1.2, tx: 15, ty: 1 });
    expect(panBy(state, 0, 0)).toBe(state);
    expect(panBy(state, Number.NaN, 1)).toBe(state);
  });

  it("zooms around the viewport centre for buttons", () => {
    const before = contentPoint(IDENTITY, { x: AREA.width / 2, y: AREA.height / 2 });
    const after = zoomAtCenter(IDENTITY, AREA, 1.2);
    expect(after.scale).toBeCloseTo(1.2, 6);
    expectPointClose(contentPoint(after, { x: AREA.width / 2, y: AREA.height / 2 }), before);
  });

  it("fits and centres a content box", () => {
    const fitted = fitTo({ x: 0, y: 0, width: 200, height: 400 }, AREA);
    // 400 * 1.15 = 460, plus padding 32*2 = 524 < 600: fits, clamped to max.
    expect(fitted.scale).toBe(FIT_MAX_SCALE);
    const center = {
      x: 100 * fitted.scale + fitted.tx,
      y: 200 * fitted.scale + fitted.ty,
    };
    expectPointClose(center, { x: AREA.width / 2, y: AREA.height / 2 });
    // The content box stays inside the padded area.
    expect(fitted.scale * 400).toBeLessThanOrEqual(AREA.height - FIT_PADDING * 2);
  });

  it("clamps fit for tiny and huge graphs", () => {
    expect(fitTo({ x: 0, y: 0, width: 8, height: 8 }, AREA).scale).toBe(FIT_MAX_SCALE);
    const huge = fitTo({ x: 0, y: 0, width: 4000, height: 4000 }, AREA);
    expect(huge.scale).toBe(FIT_MIN_SCALE);
    expect(huge.scale).toBeGreaterThanOrEqual(FIT_MIN_SCALE);
    expect(huge.scale).toBeLessThanOrEqual(FIT_MAX_SCALE);
  });

  it("shrinks an oversized graph instead of clipping it", () => {
    const content = { x: 0, y: 0, width: 500, height: 1200 };
    const fitted = fitTo(content, AREA);
    expect(fitted.scale).toBeLessThan(0.95);
    expect(content.height * fitted.scale).toBeLessThanOrEqual(AREA.height - FIT_PADDING * 2 + 0.01);
  });

  it("survives an empty content box", () => {
    const fitted = fitTo({ x: 0, y: 0, width: 0, height: 0 }, AREA);
    expect(Number.isFinite(fitted.scale)).toBe(true);
    expect(Number.isFinite(fitted.tx)).toBe(true);
    expect(Number.isFinite(fitted.ty)).toBe(true);
    expect(fitted.tx).toBeCloseTo(AREA.width / 2, 6);
    expect(fitted.ty).toBeCloseTo(AREA.height / 2, 6);
    const noArea = fitTo({ x: 0, y: 0, width: 200, height: 400 }, { width: 0, height: 0 });
    expect(noArea.scale).toBe(FIT_MIN_SCALE);
    expect(Number.isFinite(noArea.tx)).toBe(true);
  });

  it("centres a point at the current scale", () => {
    const state = centerOnPoint({ x: 300, y: 200 }, AREA, 1.5);
    expectPointClose(contentPoint(state, { x: AREA.width / 2, y: AREA.height / 2 }), {
      x: 300,
      y: 200,
    });
    expect(centerOnPoint({ x: 0, y: 0 }, AREA, 99).scale).toBe(MAX_SCALE);
  });

  it("exposes a CSS transform and keyboard shortcuts", () => {
    expect(viewportTransform({ scale: 1.25, tx: 12, ty: -8 })).toBe(
      "translate(12px, -8px) scale(1.25)",
    );
    const context = { area: AREA, bounds: { x: 0, y: 0, width: 200, height: 400 } };
    expect(keyboardViewport(IDENTITY, "0", context)).toEqual(IDENTITY);
    expect(keyboardViewport(IDENTITY, "f", context)).toEqual(fitTo(context.bounds, AREA));
    expect(keyboardViewport(IDENTITY, "+", context)?.scale).toBeCloseTo(1.2, 6);
    expect(keyboardViewport(IDENTITY, "-", context)?.scale).toBeCloseTo(1 / 1.2, 6);
    expect(keyboardViewport(IDENTITY, "ArrowDown", context)).toBeNull();
  });
});

describe("viewport persistence", () => {
  it("round-trips a state through a session storage key", () => {
    const storage = fakeStorage();
    const key = viewportStorageKey("session-1");
    expect(key).toBe("loom.graph.viewport.session-1");
    expect(readStoredViewport(key, storage)).toBeNull();
    writeStoredViewport(key, { scale: 1.1, tx: -40, ty: 12 }, storage);
    expect(readStoredViewport(key, storage)).toEqual({ scale: 1.1, tx: -40, ty: 12 });
    expect(readStoredViewport(viewportStorageKey("other"), storage)).toBeNull();
    expect(readStoredViewport(null, storage)).toBeNull();
  });

  it("ignores corrupt or out-of-range payloads", () => {
    const storage = fakeStorage({
      "loom.graph.viewport.a": "{not json",
      "loom.graph.viewport.b": JSON.stringify({ scale: 9, tx: 0, ty: 0 }),
      "loom.graph.viewport.c": JSON.stringify({ scale: 1, tx: "0", ty: 0 }),
      "loom.graph.viewport.d": JSON.stringify({ scale: 1, tx: 0, ty: 0 }),
    });
    expect(readStoredViewport("loom.graph.viewport.a", storage)).toBeNull();
    expect(readStoredViewport("loom.graph.viewport.b", storage)).toBeNull();
    expect(readStoredViewport("loom.graph.viewport.c", storage)).toBeNull();
    expect(readStoredViewport("loom.graph.viewport.d", storage)).toEqual(IDENTITY);
    expect(sanitizeViewport(null)).toBeNull();
    expect(sanitizeViewport({ scale: Number.NaN, tx: 0, ty: 0 })).toBeNull();
    expect(sanitizeViewport({ scale: 0.4, tx: 1, ty: 2 })).toEqual({ scale: 0.4, tx: 1, ty: 2 });
  });

  it("never throws when storage is unavailable", () => {
    expect(() => writeStoredViewport("k", IDENTITY, null)).not.toThrow();
    expect(readStoredViewport("k", null)).toBeNull();
    const broken: StorageLike = {
      getItem: () => {
        throw new Error("denied");
      },
      setItem: () => {
        throw new Error("denied");
      },
    };
    expect(readStoredViewport("k", broken)).toBeNull();
    expect(() => writeStoredViewport("k", IDENTITY, broken)).not.toThrow();
  });
});
