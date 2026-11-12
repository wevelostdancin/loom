import { Icon, type IconName } from "./Icons";
import type { ShellView } from "./Rail";

const ITEMS: { view: ShellView; icon: IconName; label: string }[] = [
  { view: "sessions", icon: "sessions", label: "Анализы" },
  { view: "inbox", icon: "inbox", label: "Ждут" },
  { view: "batch", icon: "batch", label: "Партии" },
  { view: "export", icon: "download", label: "Экспорт" },
  { view: "pipelines", icon: "pipelines", label: "Пайплайны" },
  { view: "skills", icon: "list", label: "Скиллы" },
];

export function MobileNav({
  view,
  onView,
  onMore,
}: {
  view: ShellView;
  onView: (view: ShellView) => void;
  onMore: () => void;
}) {
  return (
    <nav className="mobile-nav" aria-label="Основная навигация">
      {ITEMS.map((item) => (
        <button
          key={item.view}
          type="button"
          className="mobile-nav-btn"
          aria-current={view === item.view ? "page" : undefined}
          onClick={() => onView(item.view)}
        >
          <Icon name={item.icon} size={18} />
          <span>{item.label}</span>
        </button>
      ))}
      <button type="button" className="mobile-nav-btn" onClick={onMore}>
        <Icon name="settings" size={18} />
        <span>Ещё</span>
      </button>
    </nav>
  );
}
