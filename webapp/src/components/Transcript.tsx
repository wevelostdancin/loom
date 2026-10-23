import type { SessionEvent } from "../api/types";
import type { FoldResult } from "../lib/events";
import { formatClock } from "../lib/format";
import type { AppState } from "../store/appStore";
import { HitlCard } from "./HitlCard";
import { Icon, type IconName } from "./Icons";

const KIND_ICON: Record<string, IconName> = {
  stage: "cpu",
  agent_step: "graph",
  intervention: "alert",
  hitl_pending: "clock",
  verdict: "check",
  error: "alert",
  done: "check",
};

const NOISY = new Set(["pipeline_progress"]);

function rowText(event: SessionEvent): string {
  const payload = event.payload ?? {};
  const node = typeof payload.node === "string" ? payload.node : null;
  switch (event.kind) {
    case "stage":
      return `Этап · ${node ?? "?"}`;
    case "agent_step":
      return `Шаг агента · ${node ?? "?"}${payload.mode ? ` (${String(payload.mode)})` : ""}`;
    case "intervention":
      return `Вмешательство self-healing · ${String(payload.strategy ?? "зарегистрировано")}`;
    case "hitl_pending":
      return `Ожидает утверждения · ${String(payload.type ?? "?")}`;
    case "verdict":
      return `Вердикт · ${String(payload.verdict ?? "?")}`;
    case "error":
      return `Ошибка · ${String(payload.error ?? payload.exit_code ?? "?")}`;
    case "done":
      return `Сессия завершена · ${String(payload.status ?? "done")}`;
    default:
      return event.kind;
  }
}

export function Transcript({
  state,
  fold,
  busy,
  onApprove,
  onReject,
}: {
  state: AppState;
  fold: FoldResult;
  busy: boolean;
  onApprove: (choice?: string) => void;
  onReject: (comment: string) => void;
}) {
  const task = state.current?.session.task_text;
  const rows = state.events.filter((event) => !NOISY.has(event.kind) && event.kind !== "done");
  const processes = fold.processes;
  const running = processes.filter((item) => ["running", "submitted"].includes(item.status)).length;

  return (
    <div className="transcript">
      {task ? (
        <div className="user-row">
          <div className="bubble">{task}</div>
        </div>
      ) : null}
      {rows.map((event) => (
        <div key={event.seq} className="ev" data-tone={toneOf(event)}>
          <span className="ev-time">{formatClock(event.created_at ?? undefined)}</span>
          <span className="ev-icon">
            <Icon name={KIND_ICON[event.kind] ?? "terminal"} size={14} />
          </span>
          <span className="ev-body">{rowText(event)}</span>
        </div>
      ))}
      {processes.length > 0 ? (
        <div className="card">
          <div className="card-head">
            <Icon name="terminal" size={14} />
            <span className="mono">nextflow</span>
            <span>
              {processes.length} процессов{running > 0 ? ` · ${running} в работе` : ""}
            </span>
          </div>
          <div className="card-body">
            <div className="proc-list">
              {processes.slice(-24).map((process) => (
                <div key={process.process} className="proc-row">
                  <Icon
                    name={process.status === "failed" ? "alert" : "check"}
                    size={12}
                    className="proc-status"
                  />
                  <span className="proc-name">{process.process}</span>
                  <span className="proc-status" data-state={process.status}>
                    {process.status}
                    {process.tag ? ` · ${process.tag}` : ""}
                  </span>
                  <span className="proc-status">
                    {process.cpu ? `${process.cpu.toFixed(0)}%` : ""}
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      ) : null}
      {fold.error ? (
        <div className="panel" style={{ marginTop: 12 }}>
          <div className="panel-body" style={{ color: "var(--loom-error)" }}>
            <strong>Ошибка выполнения:</strong> {fold.error}
          </div>
        </div>
      ) : null}
      {fold.pending ? (
        <HitlCard pending={fold.pending} busy={busy} onApprove={onApprove} onReject={onReject} />
      ) : null}
      {!fold.pending &&
      state.current &&
      ["done", "failed", "cancelled"].includes(state.current.session.status) ? (
        <div
          className="ev"
          data-tone={state.current.session.status === "failed" ? "error" : "success"}
          style={{ marginTop: 10 }}
        >
          <span className="ev-time" />
          <span className="ev-icon">
            <Icon name="check" size={14} />
          </span>
          <span className="ev-body">
            {state.current.session.status === "done"
              ? "Анализ завершён — откройте вкладку «Отчёт»."
              : `Сессия завершена со статусом «${state.current.session.status}».`}
          </span>
        </div>
      ) : null}
    </div>
  );
}

function toneOf(event: SessionEvent): string {
  if (event.kind === "error") return "error";
  if (event.kind === "intervention") return "warn";
  if (event.kind === "verdict") return "success";
  return "neutral";
}
