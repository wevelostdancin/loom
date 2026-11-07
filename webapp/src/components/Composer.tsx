import { useEffect, useRef, useState } from "react";

import type { AgentMode } from "../api/types";
import { AGENT_MODES, AGENT_MODE_HINT, AGENT_MODE_LABEL } from "../lib/mode";
import { actions, useAppState } from "../store/appStore";
import { DataPicker } from "./DataPicker";
import { Icon } from "./Icons";
import { SessionCards } from "./SessionCards";

export interface ComposerInput {
  taskText?: string;
  dataDir?: string;
  /** How the agent should run this task; the session keeps it fixed. */
  agentMode?: AgentMode;
}

export function Composer({
  onSend,
  busy,
  disabled,
  initialValue = "",
  autoFocus = false,
  agentMode = "auto",
  onAgentMode,
  onSchedule,
}: {
  /** Sends the input; resolves to an inline error message (or null on success). */
  onSend: (input: ComposerInput) => Promise<string | null>;
  busy: boolean;
  disabled?: boolean;
  initialValue?: string;
  autoFocus?: boolean;
  agentMode?: AgentMode;
  onAgentMode?: (mode: AgentMode) => void;
  /** Opens the schedule dialog: a task can be run later, not only now. */
  onSchedule?: () => void;
}) {
  const [value, setValue] = useState(initialValue);
  const [dataDir, setDataDir] = useState<string | null>(null);
  const [picker, setPicker] = useState(false);
  // The send failure is shown here, at the point of action (ui-brief §5:
  // inline states, never a toast).
  const [error, setError] = useState<string | null>(null);
  // Rewind asks once, inline: the second click is the confirmation (no dialog).
  const [confirmRewind, setConfirmRewind] = useState(false);
  const confirmTimer = useRef<number | null>(null);
  const ref = useRef<HTMLTextAreaElement | null>(null);
  const app = useAppState();

  // The flow controls exist only while a drive is going (the DSH pattern):
  // pause/resume/steer/rewind have nothing to act on otherwise.
  const status = app.current?.session.status;
  const driveActive = app.currentId != null && (status === "running" || status === "paused");

  useEffect(() => {
    const textarea = ref.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${Math.min(textarea.scrollHeight, 220)}px`;
  }, [value]);

  useEffect(() => {
    if (!autoFocus) return;
    const timer = window.setTimeout(() => ref.current?.focus(), 0);
    return () => window.clearTimeout(timer);
  }, [autoFocus]);

  useEffect(
    () => () => {
      if (confirmTimer.current !== null) window.clearTimeout(confirmTimer.current);
    },
    [],
  );

  const canSubmit = value.trim().length > 0 && !busy && !disabled;

  const submit = async () => {
    const text = value.trim();
    if (!text || !canSubmit) return;
    // While the drive runs the composer is the steer channel: the message is
    // queued and becomes a user turn at the next step boundary.
    if (driveActive) {
      if (await actions.steerSession(text)) {
        setError(null);
        setValue("");
      }
      return;
    }
    const failure = await onSend({
      dataDir: dataDir ?? undefined,
      taskText: text,
      agentMode,
    });
    setError(failure);
    // Keep the draft on failure: an expired session must not destroy it.
    if (!failure) setValue("");
  };

  const toggleRewind = () => {
    if (confirmRewind) {
      setConfirmRewind(false);
      void actions.rewindSession();
      return;
    }
    setConfirmRewind(true);
    if (confirmTimer.current !== null) window.clearTimeout(confirmTimer.current);
    confirmTimer.current = window.setTimeout(() => setConfirmRewind(false), 4000);
  };

  return (
    <div className="composer-wrap">
      {/* The card stack above the composer (jobs / checklist / goal bar). */}
      <SessionCards />
      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <textarea
          ref={ref}
          value={value}
          rows={1}
          disabled={disabled}
          placeholder={
            driveActive
              ? "Уточнение для агента — приму на следующем шаге…"
              : "Опишите задачу или укажите папку с данными…"
          }
          aria-label={driveActive ? "Сообщение агенту" : "Текст задачи"}
          aria-describedby="composer-hint"
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              submit();
            }
          }}
        />
        {dataDir && !driveActive ? (
          <div className="composer-data">
            <Icon name="folder" size={14} />
            <span className="mono">{dataDir}</span>
            <button
              type="button"
              className="icon-btn"
              aria-label="Убрать выбранный каталог"
              onClick={() => setDataDir(null)}
            >
              <Icon name="close" size={12} />
            </button>
          </div>
        ) : null}
        <div className="composer-tools">
          <div className="composer-tools-left">
            {driveActive ? (
              <>
                {status === "running" ? (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => void actions.pauseSession()}
                  >
                    Пауза
                  </button>
                ) : (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => void actions.resumeSession()}
                  >
                    Продолжить
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  aria-pressed={confirmRewind}
                  onClick={toggleRewind}
                >
                  <Icon name="retry" size={14} />
                  {confirmRewind ? "Подтвердите возврат" : "Вернуться к сообщению"}
                </button>
                {app.steerQueued > 0 ? (
                  <span className="composer-hint">{app.steerQueued} в очереди</span>
                ) : null}
              </>
            ) : (
              <>
                {onAgentMode ? (
                  <div className="segmented composer-mode" role="group" aria-label="Режим агента">
                    {AGENT_MODES.map((mode) => (
                      <button
                        key={mode}
                        type="button"
                        data-active={agentMode === mode}
                        aria-pressed={agentMode === mode}
                        title={AGENT_MODE_HINT[mode]}
                        onClick={() => onAgentMode(mode)}
                      >
                        {AGENT_MODE_LABEL[mode]}
                      </button>
                    ))}
                  </div>
                ) : null}
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => setPicker(true)}
                  title="Выбрать смонтированный каталог с данными"
                >
                  <Icon name="folder" size={14} /> Данные
                </button>
                {onSchedule ? (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={onSchedule}
                    title="Запустить эту задачу по расписанию"
                  >
                    <Icon name="clock" size={14} /> Расписание
                  </button>
                ) : null}
              </>
            )}
          </div>
          <span className="composer-hint" id="composer-hint">
            {driveActive ? "приму на следующем шаге · ↵ отправить" : "↵ отправить · ⇧↵ строка"}
          </span>
          <button
            type="submit"
            className="btn btn-primary btn-sm composer-send"
            disabled={!canSubmit}
            aria-label={driveActive ? "Отправить в очередь" : "Запустить"}
          >
            <Icon name="send" size={14} />
            <span className="btn-label">
              {driveActive ? "В очередь" : busy ? "Запускаю…" : "Запустить"}
            </span>
          </button>
        </div>
        {error ? (
          <p className="form-error composer-error" role="alert">
            {error}
          </p>
        ) : null}
      </form>
      {picker ? <DataPicker onSelect={setDataDir} onClose={() => setPicker(false)} /> : null}
    </div>
  );
}
