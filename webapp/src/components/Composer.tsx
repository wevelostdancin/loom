import { useEffect, useRef, useState } from "react";

import { Icon } from "./Icons";

export interface ComposerInput {
  taskText?: string;
  analysisYaml?: string;
}

export function Composer({
  onSend,
  busy,
  disabled,
  initialValue = "",
  autoFocus = false,
}: {
  onSend: (input: ComposerInput) => Promise<boolean>;
  busy: boolean;
  disabled?: boolean;
  initialValue?: string;
  autoFocus?: boolean;
}) {
  const [value, setValue] = useState(initialValue);
  const [mode, setMode] = useState<"task" | "yaml">("task");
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

  const submit = async () => {
    const text = value.trim();
    if (!text || busy || disabled) return;
    const accepted = await onSend(mode === "yaml" ? { analysisYaml: text } : { taskText: text });
    // Keep the draft on failure: a rejected analysis.yaml or an expired
    // session must not destroy what the operator just pasted.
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
          placeholder={
            mode === "yaml"
              ? "Вставьте analysis.yaml (schema_version, pipeline, params…)"
              : "Опишите задачу: данные, организм, контрасты"
          }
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
        <div className="composer-tools">
          <div className="segmented" role="group" aria-label="Формат входа">
            <button
              type="button"
              data-active={mode === "task"}
              aria-pressed={mode === "task"}
              onClick={() => setMode("task")}
              title="Свободная формулировка задачи"
            >
              Задача
            </button>
            <button
              type="button"
              data-active={mode === "yaml"}
              aria-pressed={mode === "yaml"}
              onClick={() => setMode("yaml")}
              title="Готовый analysis.yaml"
            >
              analysis.yaml
            </button>
          </div>
          <span className="composer-hint" id="composer-hint">
            ↵ отправить · ⇧↵ строка
          </span>
          <button
            type="submit"
            className="btn btn-primary btn-sm composer-send"
            disabled={busy || disabled || !value.trim()}
            aria-label="Запустить анализ"
          >
            <Icon name="send" size={14} />
            <span className="btn-label">{busy ? "Ставлю…" : "Запустить"}</span>
          </button>
        </div>
      </form>
    </div>
  );
}
