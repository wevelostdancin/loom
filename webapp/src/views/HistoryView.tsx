import { useEffect, useRef, useState } from "react";

import type { SessionStatus, SessionSummary } from "../api/types";
import { Icon } from "../components/Icons";
import { formatRelative, shortId, STATUS_LABEL, STATUS_TONE, taskTitle } from "../lib/format";
import { actions, type AppState } from "../store/appStore";
import { Badge, badgeTone } from "../ui/Badge";
import { Button } from "../ui/Button";
import { DataTable, type DataTableColumn } from "../ui/DataTable";
import { EmptyState } from "../ui/EmptyState";
import { IconButton } from "../ui/IconButton";
import { PageHeader } from "../ui/PageHeader";
import { Toolbar } from "../ui/Toolbar";

import "./HistoryView.css";

const STATUS_FILTERS: ReadonlyArray<{ label: string; value: SessionStatus | undefined }> = [
  { label: "Все", value: undefined },
  { label: "В работе", value: "running" },
  { label: "Ждут решения", value: "waiting_hitl" },
  { label: "Готово", value: "done" },
  { label: "Ошибки", value: "failed" },
  { label: "Отказы", value: "refused" },
];

const SOURCE_LABEL: Record<string, string> = {
  interactive: "интерактив",
  batch: "партия",
  api: "API",
};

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

function timestamp(iso: string | null): number {
  if (!iso) return 0;
  const time = Date.parse(iso);
  return Number.isNaN(time) ? 0 : time;
}

const COLUMNS: readonly DataTableColumn<SessionSummary>[] = [
  {
    id: "task",
    header: "Задача",
    className: "hv-task",
    cell: (session) => (
      <span className="hv-task-text" title={session.task_text ?? undefined}>
        {taskTitle(session.task_text, session.session_id)}
      </span>
    ),
    sortValue: (session) => taskTitle(session.task_text, session.session_id),
  },
  {
    id: "status",
    header: "Статус",
    headerClassName: "hv-col-status",
    cell: (session) => (
      <Badge tone={badgeTone(STATUS_TONE[session.status])}>{STATUS_LABEL[session.status]}</Badge>
    ),
    sortValue: (session) => STATUS_LABEL[session.status],
  },
  {
    id: "source",
    header: "Источник",
    headerClassName: "hv-col-source",
    className: "hv-nowrap",
    cell: (session) => sourceLabel(session.source),
    sortValue: (session) => sourceLabel(session.source),
  },
  {
    id: "batch",
    header: "Партия",
    headerClassName: "hv-col-batch",
    className: "hv-nowrap hv-batch",
    cell: (session) =>
      session.batch_id ? (
        <span title={session.batch_id}>{shortId(session.batch_id)}</span>
      ) : (
        <span className="hv-dash" aria-hidden="true">
          —
        </span>
      ),
    sortValue: (session) => session.batch_id ?? "",
  },
  {
    id: "created",
    header: "Создано",
    headerClassName: "hv-col-time",
    className: "hv-nowrap hv-time",
    cell: (session) => (
      <span title={absoluteTime(session.created_at)}>
        {formatRelative(session.created_at) || "—"}
      </span>
    ),
    sortValue: (session) => timestamp(session.created_at),
  },
  {
    id: "updated",
    header: "Обновлено",
    headerClassName: "hv-col-time",
    className: "hv-nowrap hv-time",
    cell: (session) => (
      <span title={absoluteTime(session.updated_at)}>
        {formatRelative(session.updated_at) || "—"}
      </span>
    ),
    sortValue: (session) => timestamp(session.updated_at),
  },
  {
    id: "report",
    header: "Отчёт",
    headerClassName: "hv-col-report",
    className: "hv-report-cell",
    cell: (session) =>
      session.has_report ? (
        <span className="hv-report" role="img" aria-label="Отчёт готов" title="Отчёт готов">
          <Icon name="report" size={14} />
        </span>
      ) : (
        <span className="hv-dash" aria-hidden="true">
          —
        </span>
      ),
  },
];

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

  const emptyTitle = applyFiltered ? "Ничего не найдено" : "Анализов пока нет";
  const emptyText = applyFiltered
    ? "Измените запрос или сбросьте фильтр по статусу."
    : "Отправьте первую задачу — анализы появятся в этом списке.";

  const canLoadMore =
    !loading && state.sessions.length > 0 && state.sessionsOffset < state.sessionsTotal;

  return (
    <div className="content-wide hv">
      <PageHeader
        title="История"
        description="Все анализы Loom: интерактивные задачи и партии. Строка открывает журнал и отчёт анализа."
        actions={
          <div className="hv-total" aria-live="polite">
            <span className="hv-total-value">{state.sessionsTotal}</span>
            <span className="hv-total-label">
              {applyFiltered ? "по фильтру" : "всего анализов"}
            </span>
          </div>
        }
      />

      <Toolbar
        end={
          <IconButton
            label="Обновить историю"
            size="sm"
            spinning={state.sessionsLoading}
            onClick={() => void actions.refreshSessions()}
            disabled={state.sessionsLoading}
          >
            <Icon name="refresh" size={15} />
          </IconButton>
        }
      >
        <label className="search hv-search">
          <Icon name="search" size={14} />
          <span className="ui-sr-only">Поиск по задачам</span>
          <input
            type="search"
            value={queryDraft}
            onChange={(event) => setQueryDraft(event.target.value)}
            placeholder="Поиск по задаче"
            autoComplete="off"
          />
        </label>
        <div className="hv-filters" role="group" aria-label="Фильтр по статусу">
          {STATUS_FILTERS.map((filter) => {
            const active = activeStatus === filter.value;
            return (
              <Button
                key={filter.label}
                size="sm"
                variant="ghost"
                className="hv-filter"
                aria-pressed={active}
                onClick={() => actions.setStatusFilter(filter.value)}
              >
                {filter.label}
              </Button>
            );
          })}
        </div>
      </Toolbar>

      <div className="panel hv-panel">
        <DataTable
          label="История анализов"
          columns={COLUMNS}
          rows={state.sessions}
          rowKey={(session) => session.session_id}
          loading={loading}
          busy={state.sessionsLoading}
          loadingRows={6}
          loadingLabel="Загружаю историю…"
          onRowActivate={(session) => onOpen(session.session_id)}
          isRowActive={(session) => session.session_id === state.currentId}
          containerClassName="hv-table"
          empty={
            <EmptyState
              className="hv-empty"
              title={emptyTitle}
              description={emptyText}
              action={
                draftFiltered ? (
                  <Button size="sm" onClick={resetFilters}>
                    Сбросить фильтры
                  </Button>
                ) : undefined
              }
            />
          }
          footer={
            canLoadMore ? (
              <div className="hv-more">
                <span className="hv-more-count" aria-live="polite">
                  Показано {state.sessions.length} из {state.sessionsTotal}
                </span>
                <Button
                  size="sm"
                  onClick={() => void actions.loadMoreSessions()}
                  disabled={state.sessionsLoadingMore}
                >
                  {state.sessionsLoadingMore ? "Загружаю…" : "Показать ещё"}
                </Button>
              </div>
            ) : undefined
          }
        />
      </div>
    </div>
  );
}
