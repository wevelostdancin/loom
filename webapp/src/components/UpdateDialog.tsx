import { useEffect, useRef } from "react";

import type { UpdateState } from "../store/appStore";
import { Icon } from "./Icons";

/**
 * The receipt of a managed update: every step of `scripts/update.sh` with its
 * log, the failure text the server sent, and the restart it is waiting for.
 *
 * A failure is not a toast: it stays here, next to the steps, until the operator
 * has read the instruction and closes the dialog.
 */
export function UpdateDialog({ update, onClose }: { update: UpdateState; onClose: () => void }) {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);
  const closeHandler = useRef(onClose);
  closeHandler.current = onClose;

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        closeHandler.current();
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
  }, []);

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={panelRef}
        className="dialog dialog-update"
        role="dialog"
        aria-modal="true"
        aria-labelledby="update-title"
      >
        <div className="dialog-head">
          <span id="update-title">Обновление Loom</span>
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
        </div>
        <div className="dialog-body">
          {update.steps.length === 0 && !update.error ? (
            <p className="dialog-text">
              {update.running
                ? "Обновляю: проверяю дерево, делаю бэкап базы, тяну изменения и синхронизирую зависимости…"
                : "Готовлю обновление…"}
            </p>
          ) : null}
          {update.steps.length > 0 ? (
            <ol className="update-steps">
              {update.steps.map((step, index) => (
                <li key={`${step.name}-${index}`} className="update-step" data-ok={step.ok}>
                  <span className="update-step-name">
                    <Icon name={step.ok ? "check" : "alert"} size={14} />
                    {step.name}
                  </span>
                  <pre className="update-step-log">{step.log}</pre>
                </li>
              ))}
            </ol>
          ) : null}
          {update.error ? (
            <p className="form-error update-error" role="alert">
              {update.error}
            </p>
          ) : null}
          {update.restarting ? (
            <p className="dialog-text update-restarting">
              Сервер перезапускается — страница обновится сама.
            </p>
          ) : null}
          <div className="dialog-actions">
            <button ref={closeRef} type="button" className="btn" onClick={onClose}>
              Закрыть
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
