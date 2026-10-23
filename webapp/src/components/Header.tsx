import type { SessionStatus, TabKey } from "../api/types";
import { STATUS_LABEL, STATUS_TONE, formatRelative, taskTitle } from "../lib/format";
import { Icon } from "./Icons";

const TABS: { key: TabKey; label: string }[] = [
  { key: "transcript", label: "Ход" },
  { key: "graph", label: "Граф" },
  { key: "report", label: "Отчёт" },
  { key: "cost", label: "Стоимость" },
];

export function Header({
  title,
  status,
  sessionId,
  updatedAt,
  connected,
  tab,
  onTab,
  onToggleSidebar,
  onRefresh,
  busy,
}: {
  title: string | null;
  status: SessionStatus | null;
  sessionId: string | null;
  updatedAt: string | null;
  connected: boolean;
  tab: TabKey;
  onTab: (tab: TabKey) => void;
  onToggleSidebar: () => void;
  onRefresh: () => void;
  busy: boolean;
}) {
  return (
    <header className="main-head">
      <button
        type="button"
        className="icon-btn sidebar-toggle"
        aria-label="Показать список сессий"
        title="Список сессий"
        onClick={onToggleSidebar}
      >
        <Icon name="menu" />
      </button>
      <div className="main-title-wrap">
        <h1 className="main-title">{title ?? "Loom"}</h1>
        <div className="main-sub">
          {sessionId ? (
            <>
              <span className="mono">{sessionId.slice(0, 8)}</span>
              {status ? (
                <span className="chip" data-tone={STATUS_TONE[status]}>
                  {STATUS_LABEL[status]}
                </span>
              ) : null}
              {updatedAt ? <span className="hide-sm">{formatRelative(updatedAt)}</span> : null}
              <span
                className="conn"
                title={connected ? "Поток событий подключён" : "Поток событий отключён"}
              >
                <span
                  className="status-dot"
                  data-tone={connected ? "run" : "idle"}
                  style={{ marginTop: 0 }}
                />
                <span className="hide-sm">{connected ? "live" : "offline"}</span>
              </span>
            </>
          ) : (
            <span>Агентная платформа анализа данных</span>
          )}
        </div>
      </div>
      {sessionId ? (
        <div className="tabs" role="tablist" aria-label="Представление сессии">
          {TABS.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              className="tab"
              data-active={tab === item.key}
              aria-selected={tab === item.key}
              onClick={() => onTab(item.key)}
            >
              {item.label}
            </button>
          ))}
        </div>
      ) : null}
      <button
        type="button"
        className="icon-btn"
        title="Обновить"
        aria-label="Обновить"
        onClick={onRefresh}
        disabled={busy}
      >
        <Icon name="refresh" size={15} />
      </button>
    </header>
  );
}

export function sessionTitle(taskText: string | null, sessionId: string | null): string | null {
  if (!sessionId) return null;
  return taskTitle(taskText, sessionId);
}
