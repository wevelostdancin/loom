import type { CostSummary, RunMode, SessionStatus, TabKey } from "../api/types";
import {
  STATUS_LABEL,
  STATUS_TONE,
  formatDuration,
  formatRelative,
  formatTokens,
  taskTitle,
} from "../lib/format";
import { MODE_HINT, MODE_LABEL, modeOf } from "../lib/mode";
import { Button } from "../ui/Button";
import { IconButton } from "../ui/IconButton";
import { Icon } from "./Icons";

export const TABS: { key: TabKey; label: string }[] = [
  { key: "transcript", label: "Ход" },
  { key: "report", label: "Отчёт" },
  { key: "cost", label: "Токены" },
];

/** The label of any pane, for the screen-reader announcement. */
export function tabLabel(tab: TabKey): string {
  return TABS.find((item) => item.key === tab)?.label ?? "Ход";
}

export function Header({
  title,
  status,
  sessionId,
  updatedAt,
  connected,
  streamAttempt = 0,
  tab,
  onTab,
  onToggleSidebar,
  sidebarOpen,
  onPalette,
  onRefresh,
  refreshing = false,
  onStop,
  stopping,
  stopError = null,
  busy,
  onJumpToNow,
  mode,
  analysis,
  cost = null,
  phase = null,
  pending = false,
}: {
  title: string | null;
  status: SessionStatus | null;
  sessionId: string | null;
  mode?: RunMode | null;
  /** False for a conversation: the report tab is hidden. */
  analysis?: boolean | null;
  updatedAt: string | null;
  connected: boolean;
  /** Failed SSE reconnects; shown as "повтор N" instead of a silent dot. */
  streamAttempt?: number;
  tab: TabKey;
  onTab: (tab: TabKey) => void;
  onToggleSidebar: () => void;
  sidebarOpen: boolean;
  onPalette: () => void;
  onRefresh: () => void;
  /** True while the manual refresh is in flight (the icon spins). */
  refreshing?: boolean;
  onStop?: () => void;
  stopping?: boolean;
  /** A failed stop, shown inline at the button (never a toast, ui-brief §5). */
  stopError?: string | null;
  busy: boolean;
  /** Present only while the transcript is on screen and a stage is active. */
  onJumpToNow?: () => void;
  /** Live run facts (tokens, compute) — the mission strip is the only status surface. */
  cost?: CostSummary | null;
  /** Live phase phrase: «Запуск пайплайна · шаг 2/4» (stage + plan progress). */
  phase?: string | null;
  /** An open gate: the chip reads «ждёт вас» while the human is the blocker. */
  pending?: boolean;
}) {
  const canStop = status === "running" || status === "waiting_hitl" || status === "pending";
  const canJump = canStop;
  const tokens =
    cost?.by_provider.reduce((sum, item) => sum + item.input_tokens + item.output_tokens, 0) ?? 0;
  const computeSeconds = cost?.total_compute_seconds ?? 0;
  // An open gate makes the human the blocker: the chip says so, plainly.
  const chipText = pending ? "ждёт вас" : status ? STATUS_LABEL[status] : "";
  const phaseText = canStop && phase ? phase : null;
  // A conversation has no report. Tokens are real for any session (the strip
  // above shows the live count), so a chat keeps the cost view in the header
  // instead of it being a palette dead end.
  const tabs =
    analysis === false
      ? TABS.filter((item) => item.key === "transcript" || item.key === "cost")
      : TABS;
  return (
    <header className="main-head">
      <IconButton
        id="sidebar-toggle"
        className="sidebar-toggle"
        label="Открыть список анализов"
        aria-expanded={sidebarOpen}
        aria-controls="session-sidebar"
        title="Список анализов (⌘B)"
        onClick={onToggleSidebar}
      >
        <Icon name="menu" />
      </IconButton>
      <div className="main-title-wrap">
        {sessionId && tab === "transcript" ? (
          <h1 className="main-title" title={title ?? "Loom"}>
            {title ?? "Loom"}
          </h1>
        ) : (
          <div className="main-title" title={title ?? "Loom"}>
            {title ?? "Loom"}
          </div>
        )}
        <div className="main-sub">
          {sessionId ? (
            <>
              <span className="mono">{sessionId.slice(0, 8)}</span>
              {status ? (
                canJump && onJumpToNow ? (
                  <button
                    type="button"
                    className="chip chip-jump"
                    data-tone={STATUS_TONE[status]}
                    onClick={onJumpToNow}
                    title="Перейти к текущему этапу"
                  >
                    <span
                      className="status-dot"
                      data-tone={STATUS_TONE[status]}
                      aria-hidden="true"
                    />
                    {chipText}
                    {phaseText ? <span className="chip-phase">{phaseText}</span> : null}
                    {/* Visible label first, action hint hidden: WCAG 2.5.3.
                        No chevron: the chip jumps to the stage, it opens no menu. */}
                    <span className="sr-only">. Перейти к текущему этапу</span>
                  </button>
                ) : (
                  <span className="chip" data-tone={pending ? "wait" : STATUS_TONE[status]}>
                    <span
                      className="status-dot"
                      data-tone={pending ? "wait" : STATUS_TONE[status]}
                      aria-hidden="true"
                    />
                    {chipText}
                    {phaseText ? <span className="chip-phase">{phaseText}</span> : null}
                  </span>
                )
              ) : null}
              {/* The trust chip names the contract of the run in trust terms
                  (spec §3.3): authoritative, or explicitly without a verdict. */}
              {mode ? (
                <span
                  className="chip chip-mode"
                  data-mode={modeOf(mode)}
                  title={MODE_HINT[modeOf(mode)]}
                >
                  {MODE_LABEL[modeOf(mode)]}
                </span>
              ) : null}
              {updatedAt ? <span className="hide-sm">{formatRelative(updatedAt)}</span> : null}
              {tokens > 0 ? (
                <span className="hide-sm" title="Токены за сессию">
                  {formatTokens(tokens)} ток.
                </span>
              ) : null}
              {computeSeconds > 0 ? (
                <span className="hide-sm" title="Время вычислений">
                  {formatDuration(computeSeconds)}
                </span>
              ) : null}
              <span
                className="conn"
                title={
                  connected
                    ? "Поток событий подключён"
                    : streamAttempt > 0
                      ? `Поток событий отключён — повтор ${streamAttempt}`
                      : "Поток событий отключён"
                }
              >
                <span
                  className="status-dot"
                  data-tone={connected ? "run" : streamAttempt > 0 ? "wait" : "idle"}
                />
                <span>
                  {connected
                    ? "на связи"
                    : streamAttempt > 0
                      ? `повтор ${streamAttempt}`
                      : "нет связи"}
                </span>
              </span>
            </>
          ) : (
            <span>Агентная платформа анализа данных</span>
          )}
        </div>
      </div>
      {sessionId ? (
        <div className="header-tabs" role="tablist" aria-label="Представление анализа">
          {tabs.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              id={`tab-${item.key}`}
              className="header-tab"
              data-active={tab === item.key}
              aria-selected={tab === item.key}
              tabIndex={tab === item.key ? 0 : -1}
              onClick={() => onTab(item.key)}
              onKeyDown={(event) => {
                if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
                event.preventDefault();
                const index = tabs.findIndex((entry) => entry.key === item.key);
                const delta = event.key === "ArrowRight" ? 1 : -1;
                const next = tabs[(index + delta + tabs.length) % tabs.length];
                if (next) {
                  onTab(next.key);
                  window.setTimeout(() => document.getElementById(`tab-${next.key}`)?.focus(), 0);
                }
              }}
            >
              {item.label}
            </button>
          ))}
        </div>
      ) : null}
      <div className="header-actions">
        {sessionId && canStop && onStop ? (
          <Button
            variant="ghost"
            size="sm"
            className="stop-btn"
            onClick={onStop}
            loading={stopping}
            title="Остановить запуск"
          >
            <Icon name="stop" size={14} />
            <span className="btn-label">{stopping ? "Останавливаю…" : "Остановить"}</span>
          </Button>
        ) : null}
        {stopError ? (
          <span className="form-error header-stop-error" role="alert">
            {stopError}
          </span>
        ) : null}
        <IconButton label="Команды" title="Команды (⌘K)" onClick={onPalette}>
          <Icon name="search" size={16} />
        </IconButton>
        <IconButton
          label="Обновить"
          title="Обновить (R)"
          spinning={refreshing}
          onClick={onRefresh}
          disabled={busy || refreshing}
        >
          <Icon name="refresh" size={15} />
        </IconButton>
      </div>
    </header>
  );
}

export function sessionTitle(taskText: string | null, sessionId: string | null): string | null {
  if (!sessionId) return null;
  return taskTitle(taskText, sessionId);
}
