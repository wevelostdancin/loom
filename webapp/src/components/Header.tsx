import type { AgentMode, CostSummary, RunMode, SessionStatus, TabKey } from "../api/types";
import {
  STATUS_LABEL,
  STATUS_TONE,
  formatDuration,
  formatRelative,
  formatTokens,
  taskTitle,
} from "../lib/format";
import {
  AGENT_MODE_HINT,
  AGENT_MODE_LABEL,
  MODE_HINT,
  MODE_LABEL,
  agentModeOf,
  modeOf,
} from "../lib/mode";
import { Icon } from "./Icons";

export const TABS: { key: TabKey; label: string }[] = [
  { key: "transcript", label: "Ход" },
  { key: "report", label: "Отчёт" },
  { key: "cost", label: "Токены" },
];

/**
 * An Explore session's panes (spec §4.2): the same chat, plus the research
 * views — corpus, hypotheses, artifacts, journal — and the research report.
 */
export const EXPLORE_TABS: { key: TabKey; label: string }[] = [
  { key: "transcript", label: "Ход" },
  { key: "corpus", label: "Корпус" },
  { key: "hypotheses", label: "Гипотезы" },
  { key: "artifacts", label: "Артефакты" },
  { key: "journal", label: "Журнал" },
  { key: "report", label: "Отчёт" },
];

/** The label of any pane, for the screen-reader announcement. */
export function tabLabel(tab: TabKey): string {
  return [...TABS, ...EXPLORE_TABS].find((item) => item.key === tab)?.label ?? "Ход";
}

export function Header({
  title,
  status,
  sessionId,
  updatedAt,
  connected,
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
  agentMode,
  analysis,
  cost = null,
  phase = null,
  pending = false,
}: {
  title: string | null;
  status: SessionStatus | null;
  sessionId: string | null;
  mode?: RunMode | null;
  agentMode?: AgentMode | null;
  /** False for a conversation: the report tab is hidden. */
  analysis?: boolean | null;
  updatedAt: string | null;
  connected: boolean;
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
  // A conversation has no report. Tokens are real for any
  // session (the strip above shows the live count), so the cost view stays
  // reachable from the header instead of being a palette dead end.
  // An Explore session owns the research panes; a conversation keeps the
  // transcript and its tokens, and an analysis keeps the run report.
  const explore = agentModeOf(agentMode) === "explore";
  const tabs = explore
    ? EXPLORE_TABS
    : analysis === false
      ? TABS.filter((item) => item.key === "transcript" || item.key === "cost")
      : TABS;
  return (
    <header className="main-head">
      <button
        type="button"
        id="sidebar-toggle"
        className="icon-btn sidebar-toggle"
        aria-label="Открыть список анализов"
        aria-expanded={sidebarOpen}
        aria-controls="session-sidebar"
        title="Список анализов (⌘B)"
        onClick={onToggleSidebar}
      >
        <Icon name="menu" />
      </button>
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
                    {/* Visible label first, action hint hidden: WCAG 2.5.3. */}
                    <span className="sr-only">. Перейти к текущему этапу</span>
                    <Icon name="chevron" size={12} />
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
              {agentMode ? (
                <span
                  className="chip chip-mode"
                  data-mode={agentModeOf(agentMode)}
                  title={AGENT_MODE_HINT[agentModeOf(agentMode)]}
                >
                  {AGENT_MODE_LABEL[agentModeOf(agentMode)]}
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
                title={connected ? "Поток событий подключён" : "Поток событий отключён"}
              >
                <span className="status-dot" data-tone={connected ? "run" : "idle"} />
                <span className="hide-sm">{connected ? "на связи" : "нет связи"}</span>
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
          <button
            type="button"
            className="btn btn-ghost btn-sm stop-btn"
            onClick={onStop}
            disabled={stopping}
            title="Остановить запуск"
          >
            <Icon name="stop" size={14} />
            <span className="btn-label">{stopping ? "Останавливаю…" : "Остановить"}</span>
          </button>
        ) : null}
        {stopError ? (
          <span className="form-error header-stop-error" role="alert">
            {stopError}
          </span>
        ) : null}
        <button
          type="button"
          className="icon-btn"
          title="Команды (⌘K)"
          aria-label="Команды"
          onClick={onPalette}
        >
          <Icon name="search" size={16} />
        </button>
        <button
          type="button"
          className={refreshing ? "icon-btn is-spinning" : "icon-btn"}
          title="Обновить (R)"
          aria-label="Обновить"
          onClick={onRefresh}
          disabled={busy || refreshing}
        >
          <Icon name="refresh" size={15} />
        </button>
      </div>
    </header>
  );
}

export function sessionTitle(taskText: string | null, sessionId: string | null): string | null {
  if (!sessionId) return null;
  return taskTitle(taskText, sessionId);
}
