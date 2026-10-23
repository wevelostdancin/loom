import { useEffect, useRef, useState } from "react";

import type { SessionStatus } from "../api/types";
import { Icon } from "../components/Icons";
import { formatRelative, shortId, STATUS_LABEL, STATUS_TONE, taskTitle } from "../lib/format";
import { actions, type AppState } from "../store/appStore";

import "./HistoryView.css";

const STATUS_FILTERS: ReadonlyArray<{ label: string; value: SessionStatus | undefined }> = [
  { label: "Все", value: undefined },
  { label: "В работе", value: "running" },
  { label: "Ждут решения", value: "waiting_hitl" },
  { label: "Готово", value: "done" },
  { label: "Ошибки", value: "failed" },
];

const SOURCE_LABEL: Record<string, string> = {
  interactive: "интерактив",
  batch: "партия",
  api: "API",
};

const COLUMNS = 7;

function sourceLabel(source: string | null): string {
  if (!source) return "—";
  return SOURCE_LABEL[source] ?? source;
}

function absoluteTime(iso: string | null): string | undefined {
  if (!iso) return undefined;
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return undefined;
  return new Date(time).toLocaleString("ru-RU");
}

function SkeletonRows() {
  return (
    <>
      {Array.from({ length: 6 }, (_, index) => (
        <tr key={index} className="hv-skeleton-row">
          <td colSpan={COLUMNS}>
            <div className="skeleton hv-skeleton" />
          </td>
        </tr>
      ))}
    </>
  );
}

export function HistoryView({ state, onOpen }: { state: AppState; onOpen: (id: string) => void }) {
  const [queryDraft, setQueryDraft] = useState(state.filter.q);
  // Last value the view itself committed to the store; guards external resets
  // from overwriting a newer draft while a request is in flight.
  const lastPushed = useRef(state.filter.q);

  useEffect(() => {
    if (state.filter.q === lastPushed.current) return;
    lastPushed.current = state.filter.q;
    setQueryDraft(state.filter.q);
  }, [state.filter.q]);

  useEffect(() => {
    if (queryDraft === lastPushed.current) return;
    const timer = window.setTimeout(() => {
      lastPushed.current = queryDraft;
      actions.setQuery(queryDraft);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [queryDraft]);

  const activeStatus = state.filter.status;
  const applyFiltered = state.filter.q.trim() !== "" || activeStatus !== undefined;
  const draftFiltered = queryDraft.trim() !== "" || activeStatus !== undefined;
  const loading = state.sessionsLoading && state.sessions.length === 0;

  const resetFilters = () => {
    setQueryDraft("");
    lastPushed.current = "";
    if (state.filter.q) actions.setQuery("");
    if (state.filter.status) actions.setStatusFilter(undefined);
  };

  const emptyTitle = applyFiltered ? "Ничего не найдено" : "Сессий пока нет";
  const emptyText = applyFiltered
    ? "Измените запрос или сбросьте фильтр по статусу."
    : "Отправьте первую задачу — сессии появятся в этом списке.";

  return (
    <div className="content-wide hv">
      <header className="hv-head">
        <div>
          <h2 className="hv-title">История</h2>
          <p className="hv-sub">
            Все сессии Loom: интерактивные задачи и партии. Строка открывает журнал и отчёт сессии.
          </p>
        </div>
        <div className="hv-total" aria-live="polite">
          <span className="hv-total-value">{state.sessionsTotal}</span>
          <span className="hv-total-label">{applyFiltered ? "по фильтру" : "всего сессий"}</span>
        </div>
      </header>

      <div className="hv-toolbar">
        <label className="search hv-search">
          <Icon name="search" size={14} />
          <span className="hv-sr-only">Поиск по задачам</span>
          <input
            type="search"
            value={queryDraft}
            onChange={(event) => setQueryDraft(event.target.value)}
            placeholder="Поиск по задаче"
            autoComplete="off"
          />
        </label>
        <div className="filters hv-filters" role="group" aria-label="Фильтр по статусу">
          {STATUS_FILTERS.map((filter) => {
            const active = activeStatus === filter.value;
            return (
              <button
                key={filter.label}
                type="button"
                className="filter-chip"
                data-active={active ? "true" : undefined}
                aria-pressed={active}
                onClick={() => actions.setStatusFilter(filter.value)}
              >
                {filter.label}
              </button>
            );
          })}
        </div>
        <span className="hv-spacer" />
        <button
          type="button"
          className="icon-btn"
          aria-label="Обновить историю"
          title="Обновить"
          onClick={() => void actions.refreshSessions()}
          disabled={state.sessionsLoading}
        >
          <Icon
            name="refresh"
            size={15}
            className={state.sessionsLoading ? "hv-spin" : undefined}
          />
        </button>
      </div>

      <div className="panel hv-panel" aria-busy={state.sessionsLoading}>
        <div className="hv-scroll">
          <table className="hv-table">
            <thead>
              <tr>
                <th scope="col" className="hv-col-task">
                  Задача
                </th>
                <th scope="col">Статус</th>
                <th scope="col">Источник</th>
                <th scope="col">Батч</th>
                <th scope="col">Создано</th>
                <th scope="col">Обновлено</th>
                <th scope="col" className="hv-col-report">
                  Отчёт
                </th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <SkeletonRows />
              ) : state.sessions.length === 0 ? (
                <tr>
                  <td colSpan={COLUMNS} className="hv-empty-cell">
                    <div className="empty hv-empty">
                      <div>
                        <div className="empty-title">{emptyTitle}</div>
                        <div>{emptyText}</div>
                        {draftFiltered ? (
                          <button
                            type="button"
                            className="btn btn-sm hv-empty-reset"
                            onClick={resetFilters}
                          >
                            Сбросить фильтры
                          </button>
                        ) : null}
                      </div>
                    </div>
                  </td>
                </tr>
              ) : (
                state.sessions.map((session) => {
                  const title = taskTitle(session.task_text, session.session_id);
                  const current = session.session_id === state.currentId;
                  return (
                    <tr
                      key={session.session_id}
                      className="hv-row"
                      data-current={current ? "true" : undefined}
                      tabIndex={0}
                      onClick={() => onOpen(session.session_id)}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") {
                          event.preventDefault();
                          onOpen(session.session_id);
                        }
                      }}
                    >
                      <td className="hv-task" title={session.task_text ?? undefined}>
                        {title}
                      </td>
                      <td>
                        <span className="chip" data-tone={STATUS_TONE[session.status]}>
                          {STATUS_LABEL[session.status]}
                        </span>
                      </td>
                      <td className="hv-nowrap">{sourceLabel(session.source)}</td>
                      <td className="hv-nowrap hv-batch" title={session.batch_id ?? undefined}>
                        {session.batch_id ? shortId(session.batch_id) : "—"}
                      </td>
                      <td className="hv-nowrap hv-time" title={absoluteTime(session.created_at)}>
                        {formatRelative(session.created_at) || "—"}
                      </td>
                      <td className="hv-nowrap hv-time" title={absoluteTime(session.updated_at)}>
                        {formatRelative(session.updated_at) || "—"}
                      </td>
                      <td className="hv-col-report hv-report-cell">
                        {session.has_report ? (
                          <span
                            className="hv-report"
                            role="img"
                            aria-label="Отчёт готов"
                            title="Отчёт готов"
                          >
                            <Icon name="report" size={14} />
                          </span>
                        ) : (
                          <span className="hv-dash" aria-hidden="true">
                            —
                          </span>
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
        {!loading && state.sessions.length > 0 && state.sessionsOffset < state.sessionsTotal ? (
          <div className="hv-more">
            <span className="hv-more-count" aria-live="polite">
              Показано {state.sessions.length} из {state.sessionsTotal}
            </span>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => void actions.loadMoreSessions()}
              disabled={state.sessionsLoadingMore}
            >
              {state.sessionsLoadingMore ? "Загружаю…" : "Показать ещё"}
            </button>
          </div>
        ) : null}
      </div>
    </div>
  );
}
