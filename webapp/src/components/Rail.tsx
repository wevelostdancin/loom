import { Icon, type IconName } from "./Icons";

export type ShellView = "sessions" | "inbox" | "batch" | "pipelines" | "history";

const NAV: { view: ShellView; icon: IconName; label: string }[] = [
  { view: "sessions", icon: "sessions", label: "Анализы" },
  { view: "inbox", icon: "inbox", label: "Ждут меня" },
  { view: "batch", icon: "batch", label: "Партии" },
  { view: "pipelines", icon: "pipelines", label: "Пайплайны" },
  { view: "history", icon: "history", label: "История" },
];

export function Rail({
  view,
  onView,
  theme,
  onToggleTheme,
  live,
  onOpenSettings,
  inboxCount,
  overdueCount,
}: {
  view: ShellView;
  onView: (view: ShellView) => void;
  theme: "dark" | "light";
  onToggleTheme: () => void;
  live: boolean;
  onOpenSettings: () => void;
  inboxCount: number;
  overdueCount: number;
}) {
  return (
    <nav className="rail" aria-label="Основная навигация">
      <div className="rail-logo" title="Loom">
        <Icon name="logo" size={28} />
      </div>
      {NAV.map((item) => (
        <button
          key={item.view}
          type="button"
          className="rail-btn"
          title={item.label}
          aria-label={item.label}
          aria-current={view === item.view ? "page" : undefined}
          onClick={() => onView(item.view)}
        >
          <Icon name={item.icon} size={18} />
          {item.view === "inbox" && inboxCount > 0 ? (
            <span className="rail-badge" data-overdue={overdueCount > 0 || undefined}>
              {inboxCount}
            </span>
          ) : null}
        </button>
      ))}
      <div className="rail-spacer" />
      <button
        type="button"
        className="rail-btn"
        title={theme === "dark" ? "Светлая тема" : "Тёмная тема"}
        aria-label="Переключить тему"
        onClick={onToggleTheme}
      >
        <Icon name={theme === "dark" ? "sun" : "moon"} size={17} />
      </button>
      <button
        type="button"
        className="rail-btn"
        title="Настройки"
        aria-label="Настройки"
        onClick={onOpenSettings}
      >
        <Icon name="settings" size={17} />
        <span className="rail-dot" data-live={live} />
      </button>
    </nav>
  );
}
