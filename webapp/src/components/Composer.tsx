import { useEffect, useRef, useState } from "react";

import type { AgentMode } from "../api/types";
import { AGENT_MODES, AGENT_MODE_HINT, AGENT_MODE_LABEL } from "../lib/mode";
import { DataPicker } from "./DataPicker";
import { Icon } from "./Icons";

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
}: {
  onSend: (input: ComposerInput) => Promise<boolean>;
  busy: boolean;
  disabled?: boolean;
  initialValue?: string;
  autoFocus?: boolean;
  agentMode?: AgentMode;
  onAgentMode?: (mode: AgentMode) => void;
}) {
  const [value, setValue] = useState(initialValue);
  const [dataDir, setDataDir] = useState<string | null>(null);
  const [picker, setPicker] = useState(false);
  const ref = useRef<HTMLTextAreaElement | null>(null);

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

  const canSubmit = value.trim().length > 0 && !busy && !disabled;

  const submit = async () => {
    const text = value.trim();
    if (!text || !canSubmit) return;
    const accepted = await onSend({ dataDir: dataDir ?? undefined, taskText: text, agentMode });
    // Keep the draft on failure: an expired session must not destroy it.
    if (accepted) setValue("");
  };

  return (
    <div className="composer-wrap">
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
          placeholder="Опишите задачу или укажите папку с данными…"
          aria-label="Текст задачи"
          aria-describedby="composer-hint"
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              submit();
            }
          }}
        />
        {dataDir ? (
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
          </div>
          <span className="composer-hint" id="composer-hint">
            ↵ отправить · ⇧↵ строка
          </span>
          <button
            type="submit"
            className="btn btn-primary btn-sm composer-send"
            disabled={!canSubmit}
            aria-label="Запустить"
          >
            <Icon name="send" size={14} />
            <span className="btn-label">{busy ? "Запускаю…" : "Запустить"}</span>
          </button>
        </div>
      </form>
      {picker ? <DataPicker onSelect={setDataDir} onClose={() => setPicker(false)} /> : null}
    </div>
  );
}
