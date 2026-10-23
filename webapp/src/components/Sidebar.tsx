import { useMemo, useState } from "react";

import type { SessionStatus, SessionSummary } from "../api/types";
import { STATUS_LABEL, STATUS_TONE, formatRelative, taskTitle } from "../lib/format";
import type { AppState } from "../store/appStore";
import { Icon } from "./Icons";

const FILTERS: { value: SessionStatus | undefined; label: string }[] = [
  { value: undefined, label: "Все" },
  { value: "running", label: "В работе" },
  { value: "waiting_hitl", label: "Ждут решения" },
  { value: "done", label: "Готово" },
  { value: "failed", label: "Ошибки" },
];

function groupOf(iso: string | null): string {
  if (!iso) return "Раньше";
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return "Раньше";
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (time >= startOfToday) return "Сегодня";
  if (time >= startOfToday - 86_400_000) return "Вчера";
  if (time >= startOfToday - 6 * 86_400_000) return "На этой неделе";
  return "Раньше";
}

function SessionRow({
  session,
  active,
  onOpen,
}: {
  session: SessionSummary;
  active: boolean;
  onOpen: (id: string) => void;
}) {
  const tone = STATUS_TONE[session.status];
  return (
    <button
      type="button"
      className="session-item"
      data-active={active}
      onClick={() => onOpen(session.session_id)}
    >
      <span className="status-dot" data-tone={tone} aria-label={STATUS_LABEL[session.status]} />
      <span>
        <span className="session-item-title">
          {taskTitle(session.task_text, session.session_id)}
        </span>
        <span className="session-item-meta">
          <span>{STATUS_LABEL[session.status]}</span>
          <span aria-hidden="true">·</span>
          <span>{formatRelative(session.updated_at ?? session.created_at)}</span>
          {session.batch_id ? <span className="chip">батч</span> : null}
        </span>
      </span>
    </button>
  );
}

export function Sidebar({
  state,
  onOpen,
  onNew,
  onFilter,
  onQuery,
  onClose,
}: {
  state: AppState;
  onOpen: (id: string) => void;
  onNew: () => void;
  onFilter: (status?: SessionStatus) => void;
  onQuery: (q: string) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState(state.filter.q);
  const groups = useMemo(() => {
    const buckets = new Map<string, SessionSummary[]>();
    for (const session of state.sessions) {
      const key = groupOf(session.created_at);
      const list = buckets.get(key) ?? [];
      list.push(session);
      buckets.set(key, list);
    }
    return [...buckets.entries()];
  }, [state.sessions]);

  return (
    <aside className="sidebar" data-open={state.sidebarOpen}>
      <div className="sidebar-head">
        <span className="sidebar-title">Анализы</span>
        <button
          type="button"
          className="icon-btn sidebar-close"
          title="Закрыть панель"
          aria-label="Закрыть панель"
          onClick={onClose}
        >
          <Icon name="close" />
        </button>
        <button
          type="button"
          className="icon-btn"
          title="Обновить"
          aria-label="Обновить список"
          onClick={() => onQuery(state.filter.q)}
        >
          <Icon name="refresh" size={15} />
        </button>
      </div>
      <div className="sidebar-actions">
        <button type="button" className="btn btn-primary" style={{ flex: 1 }} onClick={onNew}>
          <Icon name="plus" size={14} /> Новый анализ
        </button>
      </div>
      <div style={{ padding: "0 10px 6px" }}>
        <form
          className="search"
          onSubmit={(event) => {
            event.preventDefault();
            onQuery(draft);
          }}
        >
          <Icon name="search" size={14} />
          <input
            value={draft}
            placeholder="Поиск по задачам"
            aria-label="Поиск по задачам"
            onChange={(event) => setDraft(event.target.value)}
            onBlur={() => onQuery(draft)}
          />
        </form>
      </div>
      <div className="filters" role="tablist" aria-label="Фильтр по статусу">
        {FILTERS.map((filter) => (
          <button
            key={filter.label}
            type="button"
            role="tab"
            className="filter-chip"
            data-active={state.filter.status === filter.value}
            aria-selected={state.filter.status === filter.value}
            onClick={() => onFilter(filter.value)}
          >
            {filter.label}
          </button>
        ))}
      </div>
      <div className="session-list">
        {state.sessionsLoading && state.sessions.length === 0 ? (
          <div className="empty-hint">Загружаю сессии…</div>
        ) : null}
        {!state.sessionsLoading && state.sessions.length === 0 ? (
          <div className="empty-hint">
            {state.filter.q || state.filter.status
              ? "Ничего не найдено — ослабьте фильтр."
              : "Пока нет анализов. Опишите задачу в поле ниже — Loom соберёт пайплайн и доведёт его до отчёта."}
          </div>
        ) : null}
        {groups.map(([label, items]) => (
          <div key={label}>
            <div className="session-group">{label}</div>
            {items.map((session) => (
              <SessionRow
                key={session.session_id}
                session={session}
                active={session.session_id === state.currentId}
                onOpen={onOpen}
              />
            ))}
          </div>
        ))}
      </div>
    </aside>
  );
}
