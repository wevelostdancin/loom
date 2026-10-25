import { useEffect, useRef } from "react";

import { Icon } from "./Icons";

const GROUPS: { title: string; rows: { keys: string[]; label: string }[] }[] = [
  {
    title: "Навигация",
    rows: [
      { keys: ["⌘", "K"], label: "Палитра команд" },
      { keys: ["⌘", "B"], label: "Список анализов" },
      { keys: ["⌘", "J"], label: "Панель хода" },
      { keys: ["G", "S"], label: "Анализы" },
      { keys: ["G", "B"], label: "Партии" },
      { keys: ["G", "P"], label: "Пайплайны" },
      { keys: ["G", "H"], label: "История" },
      { keys: ["?"], label: "Эта справка" },
    ],
  },
  {
    title: "Сессия",
    rows: [
      { keys: ["↵"], label: "Отправить задачу" },
      { keys: ["⇧", "↵"], label: "Новая строка" },
      { keys: ["Y"], label: "Утвердить точку" },
      { keys: ["N"], label: "Отклонить точку" },
      { keys: ["Esc"], label: "Закрыть диалог / снять выбор" },
    ],
  },
  {
    title: "Граф",
    rows: [
      { keys: ["+"], label: "Приблизить" },
      { keys: ["−"], label: "Отдалить" },
      { keys: ["0"], label: "Сбросить масштаб" },
      { keys: ["F"], label: "Вписать в экран" },
      { keys: ["↑", "↓", "←", "→"], label: "Перемещение по дереву" },
    ],
  },
];

export function ShortcutsDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    panelRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.preventDefault();
        closeRef.current();
        return;
      }
      if (event.key !== "Tab" || !panelRef.current) return;
      const items = panelRef.current.querySelectorAll<HTMLElement>("button:not([disabled])");
      const first = items[0];
      const last = items[items.length - 1];
      if (!first || !last) return;
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, [open]);

  if (!open) return null;

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) closeRef.current();
      }}
    >
      <div
        ref={panelRef}
        className="dialog"
        role="dialog"
        aria-modal="true"
        aria-label="Горячие клавиши"
        tabIndex={-1}
      >
        <div className="dialog-head">
          Горячие клавиши
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
        </div>
        <div className="dialog-body shortcuts-columns">
          {GROUPS.map((group) => (
            <section key={group.title} className="settings-section">
              <div className="settings-label">{group.title}</div>
              <div className="shortcut-grid">
                {group.rows.map((row) => (
                  <div className="shortcut-row" key={row.label}>
                    <span>{row.label}</span>
                    <span className="shortcut-keys">
                      {row.keys.map((key, index) => (
                        <kbd className="kbd" key={`${row.label}-${key}-${index}`}>
                          {key}
                        </kbd>
                      ))}
                    </span>
                  </div>
                ))}
              </div>
            </section>
          ))}
          <p className="settings-text m-0">
            В полях ввода буквенные сокращения не срабатывают — только сочетания с ⌘.
          </p>
        </div>
      </div>
    </div>
  );
}
