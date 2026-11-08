import { memo, useEffect, useMemo, useRef, useState } from "react";

import type { SessionStatus, SessionSummary } from "../api/types";
import { STATUS_LABEL, STATUS_TONE, formatRelative, taskTitle } from "../lib/format";
import { AGENT_MODE_LABEL, MODE_LABEL, agentModeOf, modeOf } from "../lib/mode";
import { useAppSelector } from "../store/appStore";
import { Icon } from "./Icons";

const FILTERS: { value: SessionStatus | undefined; label: string }[] = [
  { value: undefined, label: "Все" },
  { value: "running", label: "В работе" },
  { value: "waiting_hitl", label: "Ждут решения" },
  { value: "done", label: "Готово" },
  { value: "failed", label: "Ошибки" },
  { value: "refused", label: "Отказы" },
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
      aria-current={active ? "page" : undefined}
    >
      <span className="status-dot" data-tone={tone} aria-hidden="true" />
      <span>
        <span className="session-item-title">
          {taskTitle(session.task_text, session.session_id)}
        </span>
        <span className="session-item-meta">
          <span>{STATUS_LABEL[session.status]}</span>
          <span aria-hidden="true">·</span>
          <span>{formatRelative(session.updated_at ?? session.created_at)}</span>
          {/* The row names how the agent ran the task (auto/manual/explore),
              not the run mode: a session started in "Авто" used to read
              "Explore" here because the list showed the run mode instead. */}
          {session.agent_mode ? (
            <span className="chip" data-mode={agentModeOf(session.agent_mode)}>
              {AGENT_MODE_LABEL[agentModeOf(session.agent_mode)]}
            </span>
          ) : modeOf(session.mode) === "reproduce" ? (
            <span className="chip" data-mode="reproduce">
              {MODE_LABEL.reproduce}
            </span>
          ) : null}
          {session.batch_id ? <span className="chip">партия</span> : null}
        </span>
      </span>
    </button>
  );
}

export const Sidebar = memo(function Sidebar({
  onOpen,
  onNew,
  onFilter,
  onQuery,
  onClose,
  onLoadMore,
  onClearFilters,
  inert = false,
}: {
  onOpen: (id: string) => void;
  onNew: () => void;
  onFilter: (status?: SessionStatus) => void;
  onQuery: (q: string) => void;
  onClose: () => void;
  onLoadMore: () => void;
  onClearFilters: () => void;
  inert?: boolean;
}) {
  // Slices, not the whole snapshot: a streamed answer re-renders the
  // transcript, not the session list.
  const sessions = useAppSelector((snapshot) => snapshot.sessions);
  const sessionsTotal = useAppSelector((snapshot) => snapshot.sessionsTotal);
  const sessionsOffset = useAppSelector((snapshot) => snapshot.sessionsOffset);
  const sessionsLoading = useAppSelector((snapshot) => snapshot.sessionsLoading);
  const sessionsLoadingMore = useAppSelector((snapshot) => snapshot.sessionsLoadingMore);
  const filterQuery = useAppSelector((snapshot) => snapshot.filter.q);
  const filterStatus = useAppSelector((snapshot) => snapshot.filter.status);
  const currentId = useAppSelector((snapshot) => snapshot.currentId);
  const sidebarOpen = useAppSelector((snapshot) => snapshot.sidebarOpen);
  const [draft, setDraft] = useState(filterQuery);
  const timer = useRef<number | undefined>(undefined);

  useEffect(() => {
    setDraft(filterQuery);
  }, [filterQuery]);

  useEffect(() => () => window.clearTimeout(timer.current), []);

  const changeQuery = (value: string) => {
    setDraft(value);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => onQuery(value), 320);
  };

  const groups = useMemo(() => {
    const buckets = new Map<string, SessionSummary[]>();
    for (const session of sessions) {
      const key = groupOf(session.created_at);
      const list = buckets.get(key) ?? [];
      list.push(session);
      buckets.set(key, list);
    }
    return [...buckets.entries()];
  }, [sessions]);

  const filtered = Boolean(filterQuery || filterStatus);
  const hasMore = sessionsOffset < sessionsTotal;

  return (
    <aside
      className="sidebar"
      id="session-sidebar"
      data-open={sidebarOpen}
      aria-label="Список анализов"
      {...(inert ? { inert: "" } : {})}
    >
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
      </div>
      <div className="sidebar-actions">
        <button
          type="button"
          className="btn btn-primary btn-sm"
          onClick={onNew}
          title="Новый анализ (N)"
        >
          <Icon name="plus" size={14} /> Новый анализ
        </button>
      </div>
      <div className="sidebar-search">
        <form
          className="search"
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
            window.clearTimeout(timer.current);
            onQuery(draft);
          }}
        >
          <Icon name="search" size={14} />
          <input
            id="session-search"
            value={draft}
            placeholder="Поиск по задачам"
            aria-label="Поиск по задачам"
            onChange={(event) => changeQuery(event.target.value)}
            onKeyDown={(event) => {
              if (!event.nativeEvent.isComposing && event.key === "Escape" && draft) {
                event.stopPropagation();
                changeQuery("");
              }
            }}
          />
          {draft ? (
            <button
              type="button"
              className="icon-btn"
              aria-label="Очистить поиск"
              onClick={() => {
                changeQuery("");
                onQuery("");
              }}
            >
              <Icon name="close" size={13} />
            </button>
          ) : null}
        </form>
      </div>
      <div className="filters" role="group" aria-label="Фильтр по статусу">
        {FILTERS.map((filter) => (
          <button
            key={filter.label}
            type="button"
            className="filter-chip"
            data-active={filterStatus === filter.value}
            aria-pressed={filterStatus === filter.value}
            onClick={() => onFilter(filter.value)}
          >
            {filter.label}
          </button>
        ))}
      </div>
      <div className="session-list">
        {sessionsLoading && sessions.length === 0 ? (
          <div className="empty-hint">Загружаю анализы…</div>
        ) : null}
        {!sessionsLoading && sessions.length === 0 ? (
          <div className="empty-hint">
            {filtered ? (
              <>
                <div>Ничего не найдено.</div>
                <button type="button" className="btn btn-sm" onClick={onClearFilters}>
                  Сбросить фильтры
                </button>
              </>
            ) : (
              <>
                <div>Пока нет анализов.</div>
                <div>Начните с задачи — Loom подберёт пайплайн и доведёт её до отчёта.</div>
              </>
            )}
          </div>
        ) : null}
        {groups.map(([label, items]) => (
          <div key={label}>
            <div className="session-group">{label}</div>
            {items.map((session) => (
              <SessionRow
                key={session.session_id}
                session={session}
                active={session.session_id === currentId}
                onOpen={onOpen}
              />
            ))}
          </div>
        ))}
        {hasMore ? (
          <div className="sidebar-foot">
            <button
              type="button"
              className="btn btn-ghost btn-sm btn-block"
              disabled={sessionsLoadingMore}
              onClick={onLoadMore}
            >
              {sessionsLoadingMore ? "Загружаю…" : "Показать ещё"}
            </button>
          </div>
        ) : null}
      </div>
    </aside>
  );
});
