import { useCallback, useEffect, useState } from "react";

import { ApiError, api, EXPORT_ALL_PATH, exportPath } from "../api/client";
import type { SessionSummary } from "../api/types";
import { Icon } from "../components/Icons";
import { STATUS_LABEL, formatRelative, taskTitle } from "../lib/format";
import { actions } from "../store/appStore";
import { buttonClassName } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { PageHeader } from "../ui/PageHeader";

import "./ExportView.css";

/** The API caps one page at 100; the page walks pages up to this many rows. */
const PAGE_SIZE = 100;
const MAX_ROWS = 500;

/**
 * Walk the unfiltered session list, one page at a time.
 *
 * `null` means the session expired (401): auth state lives in the store, so
 * the caller asks it to expire the session instead of showing an error.
 */
export async function loadAllSessions(): Promise<{
  items: SessionSummary[];
  total: number;
} | null> {
  const collected: SessionSummary[] = [];
  let offset = 0;
  let knownTotal = 0;
  try {
    for (let page = 0; page < MAX_ROWS / PAGE_SIZE; page += 1) {
      const response = await api.sessions({ limit: PAGE_SIZE, offset });
      knownTotal = response.total;
      collected.push(...response.items);
      offset += response.items.length;
      if (response.items.length === 0 || collected.length >= knownTotal) break;
    }
  } catch (reason) {
    if (reason instanceof ApiError && reason.status === 401) return null;
    throw reason;
  }
  return { items: collected, total: knownTotal };
}

/**
 * Download page for every session's results.
 *
 * The artifacts panel can only show one session, and the workspace files
 * (plots, logs, notebooks) were invisible in the browser entirely. This page
 * is the one place where every run can be taken out of the container: one zip
 * per session, or one zip with all of them.
 *
 * It deliberately does NOT reuse the sidebar's session list: that list is
 * filtered and paginated (60 rows), so "all sessions" would silently mean
 * "the first page of the current filter".
 */
export function ExportView({
  sessions,
  onRefresh,
}: {
  /** Seed only; never painted: the page shows its own load state until `load` answers. */
  sessions: SessionSummary[];
  onRefresh: () => void;
}) {
  const [items, setItems] = useState<SessionSummary[]>(sessions);
  const [total, setTotal] = useState(sessions.length);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (stillActive: () => boolean = () => true) => {
    setLoading(true);
    setError(null);
    try {
      const result = await loadAllSessions();
      if (!stillActive()) return;
      if (!result) {
        // The store owns the expired-session transition; its list refresh is
        // the existing action that performs it.
        void actions.refreshSessions();
        return;
      }
      setItems(result.items);
      setTotal(result.total);
      setLoaded(true);
    } catch (reason) {
      if (!stillActive()) return;
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (stillActive()) setLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    void load(() => active);
    return () => {
      active = false;
    };
  }, [load]);

  const refresh = () => {
    void load();
    onRefresh();
  };

  return (
    <section className="content export-page" aria-labelledby="export-title">
      <PageHeader
        id="export-title"
        title="Экспорт результатов"
        description="Отчёт, артефакты, файлы workspace (графики, логи, ноутбуки) и журнал — одним zip. Данные не нужно выгружать из контейнера через терминал."
        actions={
          <>
            <button
              type="button"
              className={buttonClassName({ variant: "ghost", size: "sm" })}
              onClick={refresh}
              disabled={loading}
            >
              <Icon name="refresh" size={14} />
              {loading ? "Обновляю…" : "Обновить"}
            </button>
            <a
              className={buttonClassName({ variant: "primary", size: "sm" })}
              href={EXPORT_ALL_PATH}
              download="loom-all-sessions.zip"
            >
              <Icon name="download" size={14} />
              Скачать все сессии
            </a>
          </>
        }
      />

      {error ? (
        <div className="export-error">
          <span>{error}</span>
          <button
            type="button"
            className={buttonClassName({ variant: "ghost", size: "sm" })}
            onClick={() => void load()}
          >
            Повторить
          </button>
        </div>
      ) : null}

      {!loaded ? (
        loading ? (
          <p className="export-note">Загружаю сессии…</p>
        ) : null
      ) : items.length === 0 ? (
        <EmptyState
          title="Сессий пока нет"
          description="Запустите анализ — его результаты появятся здесь для скачивания."
        />
      ) : (
        <>
          {total > items.length ? (
            <p className="export-note">
              Показаны первые {items.length} из {total} сессий. Кнопка «Скачать все сессии»
              выгружает весь набор.
            </p>
          ) : null}
          <ul className="export-list">
            {items.map((session) => (
              <li className="export-row" key={session.session_id}>
                <div className="export-main">
                  <div className="export-title">
                    {taskTitle(session.task_text, session.session_id)}
                  </div>
                  <div className="export-meta">
                    <span className="chip">{STATUS_LABEL[session.status]}</span>
                    <span className="mono">{session.session_id.slice(0, 8)}</span>
                    {session.created_at ? <span>{formatRelative(session.created_at)}</span> : null}
                    {session.pipeline_name ? <span>{session.pipeline_name}</span> : null}
                  </div>
                </div>
                <a
                  className={buttonClassName({ variant: "ghost", size: "sm" })}
                  href={exportPath(session.session_id)}
                  download={`loom-${session.session_id}.zip`}
                  aria-label={`Скачать: ${taskTitle(session.task_text, session.session_id)}`}
                >
                  <Icon name="download" size={14} />
                  Скачать
                </a>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
