import { useEffect, useRef } from "react";

import { Icon } from "./Icons";
import { SchedulesSection } from "./SchedulesSection";

/**
 * Scheduled runs belong to the task, not to the settings screen: a schedule is
 * "run this task every N minutes", and the task is written in the composer.
 * The dialog is opened from there (and from the command palette); settings
 * keeps only what configures the platform itself.
 */
export function ScheduleDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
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
      const items = panelRef.current.querySelectorAll<HTMLElement>(
        "button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])",
      );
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
        aria-label="Запуск по расписанию"
        tabIndex={-1}
      >
        <div className="dialog-head">
          Запуск по расписанию
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
        </div>
        <div className="dialog-body">
          <p className="settings-help m-0">
            Наступившее расписание создаёт сессию с этой задачей и пишет её в «Ждут меня».
            Повторяющийся запуск можно удалить в любой момент.
          </p>
          <SchedulesSection />
        </div>
      </div>
    </div>
  );
}
