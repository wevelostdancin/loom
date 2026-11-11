import { useEffect, useState } from "react";

import type { InboxItem, JobStatus, TodoItem } from "../api/types";
import type { JobRow } from "../lib/events";
import { actions, useAppState } from "../store/appStore";
import { GoalBar } from "./GoalBar";
import { Icon } from "./Icons";
import "./SessionCards.css";

const JOB_TONE: Record<JobStatus, string> = { running: "run", done: "ok", failed: "err" };
const JOB_LABEL: Record<JobStatus, string> = {
  running: "выполняется",
  done: "завершено",
  failed: "ошибка",
};

function storedOpen(key: string, fallback: boolean): boolean {
  try {
    const raw = window.localStorage?.getItem(key);
    return raw === null || raw === undefined ? fallback : raw === "1";
  } catch {
    return fallback;
  }
}

function rememberOpen(key: string, open: boolean): void {
  try {
    window.localStorage?.setItem(key, open ? "1" : "0");
  } catch {
    // Storage is a convenience: the toggle still works for this tab.
  }
}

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

/** Read-only checklist: only the agent changes it, through `todo_write`.
 *  The header collapses the list — a long checklist must not push the
 *  conversation off screen. */
export function TodoCard({ items }: { items: TodoItem[] }) {
  const [open, setOpen] = useState(() => storedOpen("loom-todos-open", true));
  if (items.length === 0) return null;
  const done = items.filter((item) => item.status === "done").length;
  const toggle = () => {
    setOpen((value) => {
      rememberOpen("loom-todos-open", !value);
      return !value;
    });
  };
  return (
    <div className="context-card context-list" data-collapsed={!open}>
      <button
        type="button"
        className="context-head"
        aria-expanded={open}
        onClick={toggle}
        title={open ? "Свернуть чек-лист" : "Развернуть чек-лист"}
      >
        <span className="context-title">Чек-лист</span>
        <span className="context-meta">
          {done}/{items.length}
        </span>
        <span className="context-chevron" aria-hidden="true">
          <Icon name="chevron" size={13} />
        </span>
      </button>
      {open ? (
        <div className="todo-list">
          {items.map((item, index) => (
            <label className="todo-row" data-status={item.status} key={`${index}-${item.text}`}>
              <input type="checkbox" checked={item.status === "done"} disabled />
              <span
                className={
                  item.status === "done"
                    ? "todo-done"
                    : item.status === "in_progress"
                      ? "todo-progress"
                      : undefined
                }
              >
                {item.text}
              </span>
              {/* The item the agent is on right now: done/total still counts
                  only closed items, so the counter stays honest. */}
              {item.status === "in_progress" ? <span className="todo-status">в работе</span> : null}
            </label>
          ))}
        </div>
      ) : null}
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
  // One dock: a compact summary that expands into the full card stack.
  const [open, setOpen] = useState(() => storedOpen("loom-dock-open", true));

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
  const jobs = applyJobNotices(app.fold?.jobs ?? [], app.inbox, app.currentId);
  const done = app.todos.filter((item) => item.status === "done").length;
  const hasContent = app.goal !== null || jobs.length > 0 || app.todos.length > 0;
  if (!hasContent) return null;
  const toggle = () => {
    setOpen((value) => {
      rememberOpen("loom-dock-open", !value);
      return !value;
    });
  };
  return (
    <div className="context-dock" data-collapsed={!open}>
      <button
        type="button"
        className="context-dock-head"
        aria-expanded={open}
        onClick={toggle}
        title={open ? "Свернуть контекст" : "Развернуть контекст"}
      >
        <span className="context-dock-title">Контекст</span>
        {app.goal ? (
          <span className="context-dock-chip">
            Цель · раунд {app.goal.rounds}/{app.goal.max_rounds}
          </span>
        ) : null}
        {app.todos.length > 0 ? (
          <span className="context-dock-chip">
            Чек-лист {done}/{app.todos.length}
          </span>
        ) : null}
        {jobs.length > 0 ? <span className="context-dock-chip">Задачи {jobs.length}</span> : null}
        <span className="context-dock-chevron" aria-hidden="true">
          <Icon name="chevron" size={13} />
        </span>
      </button>
      {open ? (
        <div className="context-stack">
          <JobsCard jobs={jobs} />
          <TodoCard items={app.todos} />
          <GoalBar />
        </div>
      ) : null}
    </div>
  );
}
