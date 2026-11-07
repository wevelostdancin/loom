import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { appendDraft, getDraft, resetDraft, subscribeDraft } from "./draft";

describe("streaming draft store", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    resetDraft();
    vi.useRealTimers();
  });

  it("coalesces a burst of tokens into one repaint", () => {
    const listener = vi.fn();
    const unsubscribe = subscribeDraft(listener);

    appendDraft("При");
    appendDraft("вет");
    appendDraft(", мир");

    // Nothing is painted until the frame lands: a token does not re-render.
    expect(listener).not.toHaveBeenCalled();
    vi.runAllTimers();

    expect(listener).toHaveBeenCalledTimes(1);
    expect(getDraft()).toBe("Привет, мир");
    unsubscribe();
  });

  it("clears the draft in one paint when the answer settles", () => {
    const listener = vi.fn();
    subscribeDraft(listener);

    appendDraft("недописанный ответ");
    vi.runAllTimers();
    listener.mockClear();

    resetDraft();

    expect(getDraft()).toBe("");
    expect(listener).toHaveBeenCalledTimes(1);
  });

  it("ignores an empty chunk and a reset with nothing to clear", () => {
    const listener = vi.fn();
    subscribeDraft(listener);

    appendDraft("");
    resetDraft();
    vi.runAllTimers();

    expect(listener).not.toHaveBeenCalled();
  });
});
