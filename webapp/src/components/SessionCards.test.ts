import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { InboxItem, TodoItem } from "../api/types";
import type { JobRow } from "../lib/events";
import { applyJobNotices, TodoCard } from "./SessionCards";

function notice(
  jobId: string,
  exitCode: number | null,
  overrides: Partial<InboxItem> = {},
): InboxItem {
  return {
    session_id: "A",
    status: "done",
    mode: "explore",
    task_text: "task",
    actor: "tester",
    pending_type: "job_done",
    interaction_type: "approval",
    content: { job_id: jobId, command: "sleep 30", exit_code: exitCode },
    waiting_since: null,
    age_hours: 0,
    ...overrides,
  };
}

function row(id: string, status: JobRow["status"], exitCode: number | null): JobRow {
  return { id, command: "sleep 30", status, exitCode };
}

describe("TodoCard (чек-лист)", () => {
  it("renders an item in progress distinctly and counts only done items", () => {
    const items: TodoItem[] = [
      { text: "собрать матрицу", status: "done" },
      { text: "проверить QC", status: "in_progress" },
      { text: "собрать отчёт", status: "pending" },
    ];

    const html = renderToStaticMarkup(createElement(TodoCard, { items }));

    // The header counter stays done/total: in_progress is not a closed item.
    expect(html).toContain("1/3");
    expect(html).toContain("проверить QC");
    expect(html).toContain("в работе");
    expect(html).toContain('data-status="in_progress"');
    expect(html).toContain("todo-progress");
  });

  it("shows no in-progress marker for a list of pending and done items", () => {
    const items: TodoItem[] = [
      { text: "a", status: "pending" },
      { text: "b", status: "done" },
    ];

    const html = renderToStaticMarkup(createElement(TodoCard, { items }));

    expect(html).not.toContain("в работе");
    expect(html).not.toContain("todo-progress");
  });
});

describe("applyJobNotices (job rows: статусы)", () => {
  it("flips a running row to done or failed from the Inbox notice", () => {
    const jobs = [row("j1", "running", null), row("j2", "running", null)];
    const merged = applyJobNotices(jobs, [notice("j1", 0), notice("j2", 2)], "A");
    expect(merged[0]).toEqual(row("j1", "done", 0));
    expect(merged[1]).toEqual(row("j2", "failed", 2));
  });

  it("opens a row for a notice whose launch is not in the journal", () => {
    const merged = applyJobNotices([], [notice("j9", 0)], "A");
    expect(merged).toEqual([row("j9", "done", 0)]);
  });

  it("ignores other sessions and other notification kinds", () => {
    const jobs = [row("j1", "running", null)];
    const merged = applyJobNotices(
      jobs,
      [notice("j1", 0, { session_id: "B" }), notice("j1", 0, { pending_type: "schedule_fired" })],
      "A",
    );
    expect(merged).toEqual(jobs);
  });
});
