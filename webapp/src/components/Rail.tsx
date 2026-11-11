import { Icon, type IconName } from "./Icons";

export type ShellView =
  | "sessions"
  | "explore"
  | "inbox"
  | "batch"
  | "export"
  | "pipelines"
  | "skills";

const NAV: { view: ShellView; icon: IconName; label: string; hint: string }[] = [
  { view: "sessions", icon: "sessions", label: "Анализы", hint: "Анализы" },
  {
    view: "explore",
    icon: "archive",
    label: "Исследования",
    hint: "Исследования: темы, корпус, гипотезы, отчёт",
  },
  { view: "inbox", icon: "inbox", label: "Ждут меня", hint: "Ждут меня" },
  {
    view: "batch",
    icon: "batch",
    label: "Партии",
    hint: "Партии — один запуск на несколько analysis.yaml",
  },
  {
    view: "export",
    icon: "download",
    label: "Экспорт",
    hint: "Экспорт: скачать результаты всех сессий",
  },
  { view: "pipelines", icon: "pipelines", label: "Пайплайны", hint: "Пайплайны" },
  { view: "skills", icon: "list", label: "Скиллы", hint: "Скиллы" },
];

export function Rail({
  view,
  onView,
  theme,
  onToggleTheme,
  live,
  onOpenSettings,
  inboxCount,
}: {
  view: ShellView;
  onView: (view: ShellView) => void;
  theme: "dark" | "light";
  onToggleTheme: () => void;
  live: boolean;
  onOpenSettings: () => void;
  inboxCount: number;
}) {
  return (
    <nav className="rail" aria-label="Основная навигация">
      {NAV.map((item) => (
        <button
          key={item.view}
          type="button"
          className="rail-btn"
          title={item.hint}
          aria-label={item.label}
          aria-current={view === item.view ? "page" : undefined}
          onClick={() => onView(item.view)}
        >
          <Icon name={item.icon} size={18} />
          {item.view === "inbox" && inboxCount > 0 ? (
            <span className="rail-badge">{inboxCount}</span>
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
