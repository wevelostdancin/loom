import type { InboxItem } from "../api/types";
import { Icon } from "../components/Icons";
import { INTERACTION_LABEL, formatRelative, taskTitle } from "../lib/format";
import { MODE_FULL_LABEL, modeOf } from "../lib/mode";

const ESCALATION_LABEL: Record<InboxItem["escalation"], string> = {
  ok: "Ждёт вас",
  reminder: "Напоминание",
  overdue: "Просрочено",
};

const PENDING_LABEL: Record<string, string> = {
  pipeline_choice: "Выбор пайплайна",
  plan: "План",
  params: "Параметры",
  conclusion: "Вывод",
  manual_review: "Ручная проверка",
  qc_gate: "QC-контроль",
  admission: "Допуск к запуску",
  // Task 6a notifications: facts in the same Inbox, not decisions to make.
  job_done: "фоновая задача завершена",
  schedule_fired: "запущено расписанием",
};

/** Notification kinds are facts, not asks: they never wait and never age. */
function isNotice(pendingType: string | null): boolean {
  return pendingType === "job_done" || pendingType === "schedule_fired";
}

export function InboxView({
  items,
  loading,
  reminderHours,
  timeoutHours,
  onOpen,
  onRefresh,
}: {
  items: InboxItem[];
  loading: boolean;
  reminderHours: number;
  timeoutHours: number;
  onOpen: (id: string) => void;
  onRefresh: () => void;
}) {
  return (
    <section className="content inbox-page" aria-labelledby="inbox-title">
      <div className="page-head">
        <div>
          <h1 id="inbox-title" className="page-title">
            Ждут меня
          </h1>
          <p className="page-sub">
            Запуски, остановленные на решении человека. Напоминание через {reminderHours} ч, пометка
            «просрочено» через {timeoutHours} ч.
          </p>
        </div>
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          onClick={onRefresh}
          disabled={loading}
        >
          <Icon name="refresh" size={14} />
          {loading ? "Обновляю…" : "Обновить"}
        </button>
      </div>

      {items.length === 0 ? (
        <div className="empty-state inbox-empty">
          <Icon name="inbox" size={24} />
          <div>
            <div className="empty-title">Ничего не ждёт решения</div>
            <p className="empty-text">
              Когда запуску понадобится approve или reject, он появится здесь и в бейдже навигации.
            </p>
          </div>
        </div>
      ) : (
        <ul className="inbox-list">
          {items.map((item, index) => {
            const mode = modeOf(item.mode);
            const notice = isNotice(item.pending_type);
            return (
              <li
                key={`${item.session_id}-${item.pending_type ?? "hitl"}-${index}`}
                className="inbox-row"
                data-escalation={item.escalation}
              >
                <span
                  className="status-dot"
                  data-tone={notice ? undefined : "wait"}
                  aria-hidden="true"
                />
                <div className="inbox-main">
                  <div className="inbox-title">{taskTitle(item.task_text, item.session_id)}</div>
                  <div className="inbox-meta">
                    <span className="chip" data-tone={mode === "reproduce" ? "ok" : "wait"}>
                      {MODE_FULL_LABEL[mode]}
                    </span>
                    <span>
                      {PENDING_LABEL[item.pending_type ?? ""] ?? item.pending_type ?? "Решение"}
                    </span>
                    {notice ? null : (
                      <span className="inbox-kind">
                        {INTERACTION_LABEL[item.interaction_type ?? "approval"]}
                      </span>
                    )}
                    {notice ? null : (
                      <>
                        <span aria-hidden="true">·</span>
                        <span>{formatRelative(item.waiting_since)}</span>
                        <span className="inbox-age">{Math.round(item.age_hours)} ч</span>
                      </>
                    )}
                  </div>
                </div>
                {notice ? null : (
                  <span
                    className="chip inbox-escalation"
                    data-tone={
                      item.escalation === "overdue"
                        ? "err"
                        : item.escalation === "reminder"
                          ? "wait"
                          : "idle"
                    }
                  >
                    {ESCALATION_LABEL[item.escalation]}
                  </span>
                )}
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={() => onOpen(item.session_id)}
                >
                  Открыть
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
