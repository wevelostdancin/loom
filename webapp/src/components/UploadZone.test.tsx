import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, uploadFile } from "../api/client";
import type { UploadResult } from "../api/types";
import {
  AUTO_HIDE_MS,
  AUTO_HIDE_TICK_MS,
  EMPTY_UPLOAD_ZONE,
  isOversized,
  runUpload,
  SOFT_LIMIT_BYTES,
  startAutoHide,
  uploadPercent,
  uploadReducer,
  uploadZoneReducer,
  UploadTaskRow,
  UploadZone,
  type UploadAction,
  type UploadTask,
} from "./UploadZone";

// The zone is a thin shell over the API: every network path is a mock, so the
// progress, error and cancel branches are exercised without a server.
vi.mock("../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/client")>();
  return { ...actual, uploadFile: vi.fn() };
});

const mockedUpload = vi.mocked(uploadFile);

const RESULT: UploadResult = {
  name: "counts.tsv",
  path: "/tmp/uploads/S1/counts.tsv",
  size: 120,
  sha256: "abc123",
  kind: "table",
};

function sample(name: string, size: number): File {
  return new File([new Uint8Array(size)], name);
}

function collect(actions: UploadAction[]): (action: UploadAction) => void {
  return (action) => actions.push(action);
}

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("runUpload", () => {
  it("walks one file from start through progress to done", async () => {
    mockedUpload.mockImplementation(async (_sessionId, _file, options) => {
      options?.onProgress?.(30, 120);
      options?.onProgress?.(120, 120);
      return RESULT;
    });
    const controller = new AbortController();
    const actions: UploadAction[] = [];

    const result = await runUpload(
      "S1",
      sample("counts.tsv", 120),
      7,
      collect(actions),
      controller,
    );

    expect(result).toEqual(RESULT);
    expect(actions).toEqual([
      { type: "start", id: 7, name: "counts.tsv", size: 120 },
      { type: "progress", id: 7, loaded: 30, total: 120 },
      { type: "progress", id: 7, loaded: 120, total: 120 },
      { type: "done", id: 7, result: RESULT },
    ]);
    // The abort signal is what the cancel button pulls.
    expect(mockedUpload).toHaveBeenCalledWith(
      "S1",
      expect.anything(),
      expect.objectContaining({ signal: controller.signal }),
    );
  });

  it("keeps the server's detail on a rejected upload", async () => {
    mockedUpload.mockRejectedValue(new ApiError(413, "файл больше лимита (2048 МБ)"));
    const actions: UploadAction[] = [];

    const result = await runUpload(
      "S1",
      sample("big.bam", 10),
      3,
      collect(actions),
      new AbortController(),
    );

    expect(result).toBeNull();
    expect(actions).toEqual([
      { type: "start", id: 3, name: "big.bam", size: 10 },
      { type: "error", id: 3, detail: "файл больше лимита (2048 МБ)" },
    ]);
  });

  it("reports a cancelled upload as cancelled, not as an error", async () => {
    mockedUpload.mockImplementation(
      (_sessionId, _file, options) =>
        new Promise<UploadResult>((_resolve, reject) => {
          options?.signal?.addEventListener(
            "abort",
            () => reject(new ApiError(0, "upload cancelled")),
            { once: true },
          );
        }),
    );
    const controller = new AbortController();
    const actions: UploadAction[] = [];

    const pending = runUpload("S1", sample("reads.fastq", 10), 5, collect(actions), controller);
    controller.abort();
    const result = await pending;

    expect(result).toBeNull();
    expect(actions.at(-1)).toEqual({ type: "cancelled", id: 5 });
    expect(actions.some((action) => action.type === "error")).toBe(false);
  });
});

describe("uploadReducer", () => {
  it("keeps one task's phases in a single list", () => {
    const started = uploadReducer([], { type: "start", id: 1, name: "a.tsv", size: 10 });
    expect(started).toEqual([
      { id: 1, name: "a.tsv", size: 10, phase: "uploading", loaded: 0, total: 10 },
    ]);

    const progressed = uploadReducer(started, { type: "progress", id: 1, loaded: 5, total: 10 });
    expect(progressed[0]?.loaded).toBe(5);

    const done = uploadReducer(progressed, { type: "done", id: 1, result: RESULT });
    expect(done[0]).toMatchObject({ phase: "done", kind: "table" });

    expect(uploadReducer(done, { type: "clear" })).toEqual([]);
  });

  it("rounds and clamps the percentage a screen reader reads", () => {
    expect(uploadPercent(0, 0)).toBe(0);
    expect(uploadPercent(1, 3)).toBe(33);
    expect(uploadPercent(9, 3)).toBe(100);
  });

  it("warns above the soft limit instead of refusing the file", () => {
    expect(isOversized(SOFT_LIMIT_BYTES)).toBe(false);
    expect(isOversized(SOFT_LIMIT_BYTES + 1)).toBe(true);
  });
});

describe("UploadTaskRow", () => {
  function render(task: UploadTask): string {
    return renderToStaticMarkup(
      createElement(UploadTaskRow, { task, onCancel: () => {}, onDismiss: () => {} }),
    );
  }

  it("renders a per-file progress bar with a readable percentage", () => {
    const html = render({
      id: 1,
      name: "reads.fastq",
      size: 4096,
      phase: "uploading",
      loaded: 1024,
      total: 4096,
    });

    expect(html).toContain('role="progressbar"');
    expect(html).toContain('aria-valuenow="25"');
    expect(html).toContain('aria-valuetext="25%"');
    expect(html).toContain("25%");
    expect(html).toContain("Отменить загрузку reads.fastq");
  });

  it("shows the detected kind on the success line", () => {
    const html = render({
      id: 2,
      name: "counts.tsv",
      size: 120,
      phase: "done",
      loaded: 120,
      total: 120,
      kind: "table",
    });

    expect(html).toContain("Загружено");
    expect(html).toContain("таблица");
  });

  it("shows the server detail on a failed row", () => {
    const html = render({
      id: 3,
      name: "big.bam",
      size: 10,
      phase: "error",
      loaded: 0,
      total: 10,
      detail: "файл больше лимита (2048 МБ)",
    });

    expect(html).toContain('role="alert"');
    expect(html).toContain("файл больше лимита (2048 МБ)");
  });
});

describe("UploadTaskRow: dismiss", () => {
  function render(task: UploadTask): string {
    return renderToStaticMarkup(
      createElement(UploadTaskRow, { task, onCancel: () => {}, onDismiss: () => {} }),
    );
  }

  function task(phase: UploadTask["phase"]): UploadTask {
    return { id: 4, name: "reads.fastq", size: 10, phase, loaded: 10, total: 10 };
  }

  it("offers a close action on a finished row instead of cancel", () => {
    const html = render(task("done"));

    expect(html).toContain("Убрать уведомление: reads.fastq");
    expect(html).not.toContain("Отменить загрузку");
  });

  it("offers close on a failed row: an error is dismissed, never hidden by itself", () => {
    const html = render({ ...task("error"), detail: "сервер недоступен" });

    expect(html).toContain("Убрать уведомление: reads.fastq");
    expect(html).toContain("сервер недоступен");
  });

  it("offers close on a cancelled row", () => {
    expect(render(task("cancelled"))).toContain("Убрать уведомление: reads.fastq");
  });

  it("keeps cancel, not close, while the file is still uploading", () => {
    const html = render(task("uploading"));

    expect(html).toContain("Отменить загрузку reads.fastq");
    expect(html).not.toContain("Убрать уведомление");
  });
});

describe("uploadReducer: dismiss", () => {
  it("removes exactly the closed rows and keeps the others", () => {
    const started = uploadReducer([], { type: "start", id: 1, name: "a.tsv", size: 10 });
    const both = uploadReducer(started, { type: "start", id: 2, name: "b.tsv", size: 20 });

    expect(uploadReducer(both, { type: "dismiss", ids: [1] })).toEqual([both[1]]);
    expect(uploadReducer(both, { type: "dismiss", ids: [1, 2] })).toEqual([]);
  });
});

describe("uploadZoneReducer", () => {
  it("remembers a finished upload after its row is dismissed: the promote action stays", () => {
    let state = uploadZoneReducer(EMPTY_UPLOAD_ZONE, {
      type: "start",
      id: 1,
      name: "counts.tsv",
      size: 120,
    });
    state = uploadZoneReducer(state, { type: "done", id: 1, result: RESULT });
    state = uploadZoneReducer(state, { type: "dismiss", ids: [1] });

    expect(state.tasks).toEqual([]);
    // The rows are gone, but the zone still knows this session received a file.
    expect(state.hasCompleted).toBe(true);
  });

  it("does not remember a failure as a finished upload", () => {
    let state = uploadZoneReducer(EMPTY_UPLOAD_ZONE, {
      type: "start",
      id: 1,
      name: "big.bam",
      size: 10,
    });
    state = uploadZoneReducer(state, { type: "error", id: 1, detail: "слишком большой" });

    expect(state.hasCompleted).toBe(false);
  });

  it("forgets everything when the session changes", () => {
    let state = uploadZoneReducer(EMPTY_UPLOAD_ZONE, {
      type: "start",
      id: 1,
      name: "counts.tsv",
      size: 120,
    });
    state = uploadZoneReducer(state, { type: "done", id: 1, result: RESULT });

    expect(uploadZoneReducer(state, { type: "clear" })).toEqual({ tasks: [], hasCompleted: false });
  });
});

describe("startAutoHide", () => {
  function settled(phase: "done" | "cancelled" | "error", id = 1): UploadTask {
    return { id, name: "reads.fastq", size: 10, phase, loaded: 10, total: 10 };
  }

  function setup(tasks: UploadTask[], focusInside: () => boolean) {
    const dismiss = vi.fn<(ids: number[]) => void>();
    const stop = startAutoHide({ tasks: () => tasks, focusInside, dismiss });
    return { dismiss, stop };
  }

  it("hides a finished row after six seconds", () => {
    vi.useFakeTimers();
    const { dismiss, stop } = setup([settled("done")], () => false);

    vi.advanceTimersByTime(AUTO_HIDE_MS - AUTO_HIDE_TICK_MS);
    expect(dismiss).not.toHaveBeenCalled();

    vi.advanceTimersByTime(AUTO_HIDE_TICK_MS);
    expect(dismiss).toHaveBeenCalledWith([1]);
    stop();
  });

  it("hides cancelled rows too", () => {
    vi.useFakeTimers();
    const { dismiss, stop } = setup([settled("cancelled")], () => false);

    vi.advanceTimersByTime(AUTO_HIDE_MS);

    expect(dismiss).toHaveBeenCalledWith([1]);
    stop();
  });

  it("never hides an error: it waits for the user to close it", () => {
    vi.useFakeTimers();
    const { dismiss, stop } = setup([settled("error")], () => false);

    vi.advanceTimersByTime(AUTO_HIDE_MS * 5);

    expect(dismiss).not.toHaveBeenCalled();
    stop();
  });

  it("skips a tick while the keyboard focus is inside the list", () => {
    vi.useFakeTimers();
    let inside = true;
    const { dismiss, stop } = setup([settled("done")], () => inside);

    vi.advanceTimersByTime(AUTO_HIDE_MS * 2);
    expect(dismiss).not.toHaveBeenCalled();

    // Focus leaves the list: the next tick hides the row that is already due.
    inside = false;
    vi.advanceTimersByTime(AUTO_HIDE_TICK_MS);
    expect(dismiss).toHaveBeenCalledWith([1]);
    stop();
  });

  it("stops when the zone unmounts or the session changes", () => {
    vi.useFakeTimers();
    const { dismiss, stop } = setup([settled("done")], () => false);

    stop();
    vi.advanceTimersByTime(AUTO_HIDE_MS * 2);

    expect(dismiss).not.toHaveBeenCalled();
  });
});

describe("UploadZone", () => {
  it("explains why uploads are disabled before a session exists", () => {
    const html = renderToStaticMarkup(createElement(UploadZone, { sessionId: null }));

    expect(html).toContain("Выбрать файл");
    expect(html).toContain('disabled=""');
    expect(html).toContain("сначала создайте анализ");
  });

  it("offers a multiple-file picker and a drop hint once a session is open", () => {
    const html = renderToStaticMarkup(createElement(UploadZone, { sessionId: "S1" }));

    expect(html).toContain('type="file"');
    expect(html).toContain("multiple");
    expect(html).toContain("перетащите файлы");
    expect(html).not.toContain('disabled=""');
  });
});
