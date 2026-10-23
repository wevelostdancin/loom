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
}: {
  onSend: (input: ComposerInput) => void;
  busy: boolean;
  disabled?: boolean;
}) {
  const [value, setValue] = useState("");
  const [mode, setMode] = useState<"task" | "yaml">("task");
  const ref = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    const textarea = ref.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${Math.min(textarea.scrollHeight, 220)}px`;
  }, [value]);

  const submit = () => {
    const text = value.trim();
    if (!text || busy || disabled) return;
    onSend(mode === "yaml" ? { analysisYaml: text } : { taskText: text });
    setValue("");
  };

  return (
    <div className="composer-wrap">
      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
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
              : "Опишите задачу: данные, организм, контрасты — Loom подберёт пайплайн и проведёт анализ"
          }
          aria-label="Текст задачи"
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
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
              onClick={() => setMode("task")}
              title="Свободная формулировка задачи"
            >
              Задача
            </button>
            <button
              type="button"
              data-active={mode === "yaml"}
              onClick={() => setMode("yaml")}
              title="Готовый analysis.yaml"
            >
              analysis.yaml
            </button>
          </div>
          <span className="composer-hint">⌘↵ — отправить</span>
          <button
            type="submit"
            className="btn btn-primary btn-sm"
            style={{ height: 28, paddingInline: 10 }}
            disabled={busy || disabled || !value.trim()}
            aria-label="Запустить анализ"
          >
            <Icon name="send" size={14} />
            {busy ? "Ставлю в очередь…" : "Запустить"}
          </button>
        </div>
      </form>
    </div>
  );
}
