import { useEffect, useState } from "react";

import { api } from "../api/client";
import type { ShareLink } from "../api/types";
import { actions } from "../store/appStore";
import { Icon } from "./Icons";

/** Create/revoke an expiring read-only link; the token is shown once. */
export function ShareDialog({
  sessionId,
  onClose,
}: {
  sessionId: string;
  onClose: () => void;
}) {
  const [ttl, setTtl] = useState(7);
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<{ url: string; expires_at: string } | null>(null);
  const [links, setLinks] = useState<ShareLink[]>([]);
  const [copied, setCopied] = useState(false);

  const loadLinks = async () => {
    try {
      const result = await api.shares(sessionId);
      setLinks(result.items);
    } catch {
      // The list is informational; creation errors are surfaced separately.
    }
  };

  useEffect(() => {
    void loadLinks();
    return () => {
      // no timers to clear
    };
  }, [sessionId]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.isComposing) onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const create = async () => {
    setBusy(true);
    try {
      const result = await api.createShare(sessionId, ttl);
      setCreated({
        url: window.location.origin + result.url_path,
        expires_at: result.expires_at,
      });
      await loadLinks();
      actions.toast("Ссылка создана — токен показан один раз", "success");
    } catch (error) {
      actions.toast(error instanceof Error ? error.message : String(error), "error");
    } finally {
      setBusy(false);
    }
  };

  const copy = async () => {
    if (!created) return;
    try {
      await navigator.clipboard.writeText(created.url);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      actions.toast("Не удалось скопировать — выделите ссылку вручную", "error");
    }
  };

  const revoke = async () => {
    try {
      const result = await api.revokeShares(sessionId);
      setCreated(null);
      await loadLinks();
      actions.toast("Ссылки отозваны: " + result.revoked, "info");
    } catch (error) {
      actions.toast(error instanceof Error ? error.message : String(error), "error");
    }
  };

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="dialog" role="dialog" aria-modal="true" aria-label="Поделиться отчётом">
        <div className="dialog-head">
          Поделиться отчётом
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
        </div>
        <div className="dialog-body">
          <p className="settings-help">
            Read-only страница с отчётом и verdict. Ссылка не даёт доступа к API и истекает; токен
            хранится только в виде хеша.
          </p>
          <div className="settings-row">
            <label htmlFor="share-ttl">Срок действия</label>
            <select
              id="share-ttl"
              value={ttl}
              onChange={(event) => setTtl(Number(event.target.value))}
            >
              <option value={1}>1 день</option>
              <option value={7}>7 дней</option>
              <option value={30}>30 дней</option>
            </select>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy}
              onClick={() => void create()}
            >
              {busy ? "Создаю…" : "Создать ссылку"}
            </button>
          </div>
          {created ? (
            <div className="share-result">
              <div className="mono share-url">{created.url}</div>
              <div className="share-actions">
                <button type="button" className="btn btn-sm" onClick={() => void copy()}>
                  <Icon name={copied ? "check" : "copy"} size={14} />
                  {copied ? "Скопировано" : "Копировать"}
                </button>
                <span className="settings-help">
                  до {new Date(created.expires_at).toLocaleDateString("ru-RU")}
                </span>
              </div>
            </div>
          ) : null}
          {links.length > 0 ? (
            <div className="share-list">
              <div className="settings-label">Существующие ссылки</div>
              {links.map((link) => (
                <div key={link.created_at + link.expires_at} className="share-row">
                  <span>{link.active ? "активна" : "истекла"}</span>
                  <span className="mono">
                    {new Date(link.expires_at).toLocaleDateString("ru-RU")}
                  </span>
                </div>
              ))}
              <button type="button" className="btn btn-danger btn-sm" onClick={() => void revoke()}>
                Отозвать все ссылки
              </button>
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
