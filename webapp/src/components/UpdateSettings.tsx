import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { api } from "../api/client";
import type { SystemVersion, UpdateCheckResponse, UpdateStatusResponse } from "../api/types";
import {
  describeUpdateCheck,
  deployLabel,
  isTerminalUpdateState,
  pollUpdate,
  updateFailureText,
  updateStateLabel,
} from "../lib/update";
import { ConfirmDialog } from "./ConfirmDialog";
import { Icon } from "./Icons";

function reasonText(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason);
}

/**
 * Settings → "Обновление": what this server runs, and the self-update flow.
 *
 * Checking is an explicit action (no boot-time request): a deployment behind a
 * proxy should not probe the registry just because someone opened the page.
 * The update itself is manual, confirmed, and watched from here: the API
 * restarts under the poll, so connection errors are the expected case.
 */
export function UpdateSettings({
  onConfirmingChange,
}: {
  /** The parent dialog keeps its own Escape/Tab handling while the confirm is up. */
  onConfirmingChange?: (open: boolean) => void;
}) {
  const [version, setVersion] = useState<SystemVersion | null>(null);
  const [versionError, setVersionError] = useState<string | null>(null);
  const [check, setCheck] = useState<UpdateCheckResponse | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [applying, setApplying] = useState(false);
  const [status, setStatus] = useState<UpdateStatusResponse | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const stopPoll = useRef<(() => void) | null>(null);
  const statusRef = useRef<HTMLDivElement | null>(null);
  const confirmingChange = useRef(onConfirmingChange);
  confirmingChange.current = onConfirmingChange;

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const view = await api.systemVersion();
        if (alive) setVersion(view);
      } catch (reason) {
        if (alive) setVersionError(reasonText(reason));
      }
    })();
    return () => {
      alive = false;
      stopPoll.current?.();
    };
  }, []);

  const checkUpdates = async () => {
    setChecking(true);
    setCheckError(null);
    setProblem(null);
    try {
      setCheck(await api.updateCheck(true));
    } catch (reason) {
      setCheckError(reasonText(reason));
    } finally {
      setChecking(false);
    }
  };

  const setConfirmOpen = (open: boolean) => {
    setConfirming(open);
    confirmingChange.current?.(open);
  };

  const apply = async () => {
    setConfirmOpen(false);
    setApplying(true);
    setProblem(null);
    setStatus(null);
    const before = version?.started_at ?? null;
    try {
      await api.startUpdate();
    } catch (reason) {
      setApplying(false);
      setProblem(`Не удалось начать обновление: ${reasonText(reason)}`);
      return;
    }
    stopPoll.current = pollUpdate({
      beforeStartedAt: before,
      status: api.updateStatus,
      version: api.systemVersion,
      onStatus: (next) => {
        setStatus(next);
        if (isTerminalUpdateState(next.state)) setApplying(false);
      },
      onReload: () => window.location.reload(),
      onGiveUp: (detail) => {
        setApplying(false);
        setProblem(detail);
      },
    });
  };

  // The confirm closes and the "Обновить" button unmounts when the update
  // starts: move the focus to the progress line so it stays inside the modal.
  useEffect(() => {
    if (applying) statusRef.current?.focus();
  }, [applying]);

  const view = describeUpdateCheck(check, checking);
  const failed = status?.state === "failed" || status?.state === "rolled_back";
  const canApply = check?.supported === true && check.available === true && !applying;
  const statusText = applying
    ? status
      ? `Обновление: ${updateStateLabel(status.state)}`
      : "Запускаю обновление…"
    : failed && status
      ? updateFailureText(status)
      : status?.state === "done"
        ? "Обновление завершено. Если страница не перезагрузилась сама, перезагрузите её."
        : null;

  return (
    <section className="settings-section">
      <div className="settings-label">Обновление</div>
      <p className="settings-help">
        Проверка новой сборки на сервере и обновление контейнера. Проверка только читает реестр,
        обновление запускается после подтверждения.
      </p>
      <dl className="settings-facts">
        <div>
          <dt>Версия</dt>
          <dd className="mono">{version?.version ?? "…"}</dd>
        </div>
        <div>
          <dt>Коммит</dt>
          <dd className="mono">{version?.commit ? version.commit.slice(0, 12) : "—"}</dd>
        </div>
        <div>
          <dt>Развёртывание</dt>
          <dd>{deployLabel(version?.deploy ?? null)}</dd>
        </div>
      </dl>
      {versionError ? (
        <p className="form-error" role="alert">
          Версия недоступна: {versionError}
        </p>
      ) : null}
      <div className="settings-row settings-update-actions">
        <button
          type="button"
          className="btn btn-sm"
          disabled={checking || applying}
          onClick={() => void checkUpdates()}
        >
          {checking ? "Проверяю…" : "Проверить обновления"}
        </button>
        {canApply ? (
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={() => setConfirmOpen(true)}
          >
            <Icon name="download" size={14} /> Обновить
          </button>
        ) : null}
      </div>
      {view ? (
        <div className="settings-text" role="status" data-tone={view.tone}>
          {view.text}
        </div>
      ) : null}
      {checkError ? (
        <p className="form-error" role="alert">
          Проверка не удалась: {checkError}
        </p>
      ) : null}
      {statusText ? (
        <div
          ref={statusRef}
          tabIndex={-1}
          className={failed ? "form-error" : "settings-text"}
          role={failed ? "alert" : "status"}
        >
          {statusText}
        </div>
      ) : null}
      {problem ? (
        <p className="form-error" role="alert">
          {problem}
        </p>
      ) : null}
      {confirming
        ? createPortal(
            <ConfirmDialog
              title="Обновить Loom?"
              body="Сервер скачает новую сборку, перезапустит api и worker и проверит здоровье. Идущие анализы будут приостановлены; если новая сборка не поднимется, вернётся предыдущая. Страница перезагрузится сама."
              confirmLabel="Обновить"
              onCancel={() => setConfirmOpen(false)}
              onConfirm={() => void apply()}
            />,
            document.body,
          )
        : null}
    </section>
  );
}
