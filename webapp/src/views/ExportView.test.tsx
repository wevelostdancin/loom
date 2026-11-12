import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, api } from "../api/client";
import type { SessionSummary } from "../api/types";
import { ExportView, loadAllSessions } from "./ExportView";

vi.mock("../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/client")>();
  return { ...actual, api: { ...actual.api, sessions: vi.fn() } };
});

const sessions = vi.mocked(api.sessions);

function summary(id: string): SessionSummary {
  return {
    session_id: id,
    status: "done",
    source: "web",
    batch_id: null,
    task_text: `task ${id}`,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    pending_type: null,
    has_report: false,
    mode: "reproduce",
    agent_mode: "auto",
    actor: "tester",
    pipeline_name: null,
    data_dir: null,
  };
}

function rows(count: number, prefix: string): SessionSummary[] {
  return Array.from({ length: count }, (_, index) => summary(`${prefix}-${index}`));
}

function page(items: SessionSummary[], total: number, offset = 0) {
  return { items, total, limit: 100, offset };
}

beforeEach(() => {
  sessions.mockReset();
});

describe("loadAllSessions", () => {
  it("walks the unfiltered list page by page", async () => {
    sessions
      .mockResolvedValueOnce(page(rows(100, "a"), 250))
      .mockResolvedValueOnce(page(rows(100, "b"), 250, 100))
      .mockResolvedValueOnce(page(rows(50, "c"), 250, 200));

    const result = await loadAllSessions();

    expect(result?.items).toHaveLength(250);
    expect(result?.total).toBe(250);
    expect(sessions.mock.calls.map(([query]) => query?.offset)).toEqual([0, 100, 200]);
  });

  it("stops at the page cap instead of walking a huge list forever", async () => {
    sessions.mockResolvedValue(page(rows(100, "a"), 10_000));

    const result = await loadAllSessions();

    expect(sessions).toHaveBeenCalledTimes(5);
    expect(result?.items).toHaveLength(500);
  });

  it("reports an expired session as null so the store can expire it", async () => {
    sessions.mockRejectedValue(new ApiError(401, "Сессия истекла"));

    await expect(loadAllSessions()).resolves.toBeNull();
  });

  it("rethrows a real failure for the page to show", async () => {
    sessions.mockRejectedValue(new ApiError(500, "boom"));

    await expect(loadAllSessions()).rejects.toThrow("boom");
  });
});

describe("ExportView first paint", () => {
  it("starts in its own load state instead of a borrowed page", () => {
    const html = renderToStaticMarkup(createElement(ExportView, { onRefresh: () => {} }));

    expect(html).toContain("Загружаю сессии…");
    // Nothing is painted before the page's own answer: no borrowed rows, no
    // half-filled list.
    expect(html).not.toContain("export-row");
  });
});
