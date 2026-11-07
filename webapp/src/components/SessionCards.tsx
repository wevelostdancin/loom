import { useEffect } from "react";

import type { InboxItem, JobStatus, TodoItem } from "../api/types";
import type { JobRow } from "../lib/events";
import { actions, useAppState } from "../store/appStore";
import { GoalBar } from "./GoalBar";
import "./SessionCards.css";

const JOB_TONE: Record<JobStatus, string> = { running: "run", done: "ok", failed: "err" };
const JOB_LABEL: Record<JobStatus, string> = {
  running: "выполняется",
  done: "завершено",
  failed: "ошибка",
};

/** One job = one row (the DSH jobs pattern): status dot, truncated command,
 *  exit-code capsule on the same line. Appears only when jobs exist. */
function JobsCard({ jobs }: { jobs: JobRow[] }) {
  if (jobs.length === 0) return null;
  return (
    <div className="context-card context-list">
      <div className="context-title">Фоновые задачи</div>
      {jobs.map((job) => (
        <div className="job-row" key={job.id}>
          <span
            className="status-dot"
            data-tone={JOB_TONE[job.status]}
            title={JOB_LABEL[job.status]}
            aria-hidden="true"
          />
          <span className="job-command mono" title={job.command}>
            {job.command}
          </span>
          <span className="sr-only">{JOB_LABEL[job.status]}</span>
          {job.exitCode !== null ? (
            <span className="chip job-exit">exit {job.exitCode}</span>
          ) : null}
        </div>
      ))}
    </div>
  );
}

/** Read-only checklist: only the agent changes it, through `todo_write`. */
function TodoCard({ items }: { items: TodoItem[] }) {
  if (items.length === 0) return null;
  return (
    <div className="context-card context-list">
      <div className="context-title">Чек-лист</div>
      {items.map((item, index) => (
        <label className="todo-row" key={`${index}-${item.text}`}>
          <input type="checkbox" checked={item.status === "done"} disabled />
          <span className={item.status === "done" ? "todo-done" : undefined}>{item.text}</span>
        </label>
      ))}
    </div>
  );
}

/**
 * Job closes ride the Inbox notice (the durable `job_done` record carries
 * {job_id, command, exit_code}): merge them over the journal-derived rows of
 * one session, so a finished job never stays «running» on screen.
 */
export function applyJobNotices(jobs: JobRow[], inbox: InboxItem[], sessionId: string): JobRow[] {
  const rows = new Map(jobs.map((job) => [job.id, job]));
  for (const item of inbox) {
    if (item.session_id !== sessionId || item.pending_type !== "job_done") continue;
    const content = item.content as {
      job_id?: unknown;
      command?: unknown;
      exit_code?: unknown;
    } | null;
    if (!content || typeof content.job_id !== "string") continue;
    const code = typeof content.exit_code === "number" ? content.exit_code : null;
    const previous = rows.get(content.job_id);
    rows.set(content.job_id, {
      id: content.job_id,
      command: typeof content.command === "string" ? content.command : (previous?.command ?? ""),
      status: code !== null && code !== 0 ? "failed" : "done",
      exitCode: code,
    });
  }
  return [...rows.values()];
}

/**
 * The card stack above the composer (DSH: Todo → Goal → composer). Nothing
 * renders until there is content; the cards never appear on the welcome page.
 */
export function SessionCards() {
  const app = useAppState();

  // Quiet freshness while the stack is on screen: goal rounds advance at round
  // boundaries and the agent writes checklist items mid-drive.
  useEffect(() => {
    if (!app.currentId) return;
    const timer = window.setInterval(() => {
      void actions.refreshGoal();
      void actions.refreshTodos();
    }, 20_000);
    return () => window.clearInterval(timer);
  }, [app.currentId]);

  if (!app.currentId) return null;
  return (
    <div className="context-stack">
      <JobsCard jobs={applyJobNotices(app.fold?.jobs ?? [], app.inbox, app.currentId)} />
      <TodoCard items={app.todos} />
      <GoalBar />
    </div>
  );
}
