import { useEffect, useRef, useState } from "react";

import { api } from "../api/client";
import type { AppState } from "../store/appStore";
import { actions } from "../store/appStore";
import { Icon } from "./Icons";

export function SettingsDialog({
  state,
  theme,
  onTheme,
  onClose,
}: {
  state: AppState;
  theme: "dark" | "light";
  onTheme: (theme: "dark" | "light") => void;
  onClose: () => void;
}) {
  const [batching, setBatching] = useState(false);
  const [batchStatus, setBatchStatus] = useState<string | null>(null);
  const [version, setVersion] = useState<string | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  // The dialog is controlled by App, which recreates ``onClose`` every render.
  // Keep the latest callback in a ref so the Escape listener below is mounted
  // once (re-subscribing on every parent render would also steal focus).
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    panelRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        closeRef.current();
        return;
      }
      if (event.key !== "Tab" || !panelRef.current) return;
      const focusable = panelRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])',
      );
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (!first || !last) return;
      if (
        event.shiftKey &&
        (document.activeElement === first || document.activeElement === panelRef.current)
      ) {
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
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 60,
        background: "var(--loom-bg-mask)",
        display: "grid",
        placeItems: "center",
      }}
      onClick={onClose}
      role="presentation"
    >
      <div
        ref={panelRef}
        className="panel"
        style={{ width: "min(100%, 460px)", margin: 20 }}
        role="dialog"
        aria-modal="true"
        aria-label="Настройки"
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="panel-head">
          Настройки
          <button
            type="button"
            className="icon-btn"
            style={{ marginLeft: "auto" }}
            onClick={onClose}
            aria-label="Закрыть"
          >
            <Icon name="close" />
          </button>
        </div>
        <div className="panel-body" style={{ display: "grid", gap: 14 }}>
          <div>
            <div className="sidebar-title" style={{ marginBottom: 6 }}>
              Тема
            </div>
            <div className="segmented">
              <button type="button" data-active={theme === "dark"} onClick={() => onTheme("dark")}>
                Тёмная
              </button>
              <button
                type="button"
                data-active={theme === "light"}
                onClick={() => onTheme("light")}
              >
                Светлая
              </button>
            </div>
          </div>
          <div>
            <div className="sidebar-title" style={{ marginBottom: 6 }}>
              Сервер
            </div>
            <div style={{ fontSize: 12, color: "var(--loom-label-3)", lineHeight: "18px" }}>
              Режим доступа: {state.auth?.open_mode ? "без токена (локальный)" : "по токену"}
              <br />
              Сессий в базе: {state.sessionsTotal}
              {version ? (
                <>
                  <br />
                  Версия: {version}
                </>
              ) : null}
            </div>
            <button
              type="button"
              className="btn btn-sm"
              style={{ marginTop: 8 }}
              onClick={async () => {
                try {
                  const response = await fetch("/health");
                  const body = (await response.json()) as { version?: string };
                  setVersion(body.version ?? "—");
                } catch {
                  setVersion("недоступен");
                }
              }}
            >
              Проверить /health
            </button>
          </div>
          <div>
            <div className="sidebar-title" style={{ marginBottom: 6 }}>
              Батч
            </div>
            <button
              type="button"
              className="btn btn-sm"
              disabled={batching}
              onClick={async () => {
                setBatching(true);
                try {
                  const batches = await api.batches(1);
                  setBatchStatus(
                    batches.items[0]
                      ? `Последний батч: ${batches.items[0].batch_id}`
                      : "Батчей нет",
                  );
                } catch (error) {
                  setBatchStatus(error instanceof Error ? error.message : String(error));
                } finally {
                  setBatching(false);
                }
              }}
            >
              {batching ? "Проверяю…" : "Последний батч"}
            </button>
            {batchStatus ? <div style={{ marginTop: 6, fontSize: 12 }}>{batchStatus}</div> : null}
          </div>
          <div style={{ borderTop: "0.5px solid var(--loom-border-1)", paddingTop: 12 }}>
            <button type="button" className="btn btn-danger" onClick={() => void actions.logout()}>
              Выйти из сессии
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
