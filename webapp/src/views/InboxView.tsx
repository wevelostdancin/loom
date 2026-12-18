import type { InboxItem } from "../api/types";
import { Icon } from "../components/Icons";
import { INTERACTION_LABEL, formatRelative, taskTitle } from "../lib/format";
import { MODE_FULL_LABEL, modeOf } from "../lib/mode";
import { AsyncState } from "../ui/AsyncState";

const PENDING_LABEL: Record<string, string> = {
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

export function InboxView({
  items,
  loading,
  error,
  onOpen,
  onRefresh,
  onDismiss,
  onClearNotices,
  onExport,
}: {
  items: InboxItem[];
  loading: boolean;
  error?: string | null;
  onOpen: (id: string) => void;
  onRefresh: () => void;
  onDismiss: (notificationId: number) => void;
  onClearNotices: () => void;
  onExport: () => void;
}) {
  // A notice is any row the server stamped with a notification_id
  // (loom/server/inbox.py): the kind list belongs to the backend, so the page
  // must not enumerate it — an unknown kind is still a fact, not an ask.
  const hasNotices = items.some((item) => item.notification_id != null);
  return (
    <section className="content inbox-page" aria-labelledby="inbox-title">
      <div className="page-head">
        <div>
          <h1 id="inbox-title" className="page-title">
            Ждут меня
          </h1>
          <p className="page-sub">
            Запуски, остановленные на решении человека, и уведомления о завершённых задачах.
          </p>
        </div>
        <div className="inbox-actions">
          <button type="button" className="btn btn-ghost btn-sm" onClick={onExport}>
            <Icon name="download" size={14} />
            Экспорт
          </button>
          {hasNotices ? (
            <button type="button" className="btn btn-ghost btn-sm" onClick={onClearNotices}>
              <Icon name="close" size={14} />
              Скрыть уведомления
            </button>
          ) : null}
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
      </div>

      {error ? (
        <AsyncState
          phase="error"
          compact
          title={error}
          description="Список ожидающих решений не был получен."
          onRetry={onRefresh}
        />
      ) : items.length === 0 ? (
        <div className="empty-state inbox-empty">
          <Icon name="inbox" size={24} />
          <div>
            <div className="empty-title">Ничего не ждёт решения</div>
            <p className="empty-text">
              Когда запуску понадобится approve или reject, он появится здесь и в бейдже навигации.
              Уведомления о завершённых задачах можно скрыть.
            </p>
          </div>
        </div>
      ) : (
        <ul className="inbox-list">
          {items.map((item, index) => {
            const mode = modeOf(item.mode);
            const notice = item.notification_id != null;
            const notificationId = item.notification_id;
            return (
              <li
                key={
                  item.notification_id != null
                    ? `notice-${item.notification_id}`
                    : `${item.session_id}-${item.pending_type ?? "hitl"}-${index}`
                }
                className="inbox-row"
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
                <div className="inbox-row-actions">
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => onOpen(item.session_id)}
                  >
                    Открыть
                  </button>
                  {notice && notificationId != null ? (
                    <button
                      type="button"
                      className="btn btn-ghost btn-sm"
                      aria-label={`Скрыть уведомление: ${taskTitle(item.task_text, item.session_id)}`}
                      onClick={() => onDismiss(notificationId)}
                    >
                      Скрыть
                    </button>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
