import { useEffect, useRef, useState } from "react";

import type { RunMode } from "../api/types";
import { DataPicker } from "./DataPicker";
import { Icon } from "./Icons";

export interface ComposerInput {
  taskText?: string;
  analysisYaml?: string;
  mode: RunMode;
  dataDir?: string;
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
  const [mode, setMode] = useState<RunMode>("explore");
  const [inputMode, setInputMode] = useState<"task" | "yaml">("task");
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

  const chooseMode = (next: RunMode) => {
    setMode(next);
    if (next === "reproduce") setInputMode("yaml");
  };

  const canSubmit =
    value.trim().length > 0 && !busy && !disabled && (mode === "explore" || inputMode === "yaml");

  const submit = async () => {
    const text = value.trim();
    if (!text || !canSubmit) return;
    const accepted = await onSend({
      mode,
      dataDir: dataDir ?? undefined,
      ...(inputMode === "yaml" ? { analysisYaml: text } : { taskText: text }),
    });
    // Keep the draft on failure: a rejected analysis.yaml or an expired
    // session must not destroy what the operator just pasted.
    if (accepted) setValue("");
  };

  return (
    <div className="composer-wrap">
      <div className="mode-switch" role="group" aria-label="Режим запуска">
        <button
          type="button"
          className="mode-option"
          data-active={mode === "reproduce"}
          aria-pressed={mode === "reproduce"}
          onClick={() => chooseMode("reproduce")}
        >
          <span className="mode-option-title">Воспроизвести</span>
          <span className="mode-option-hint">analysis.yaml · авторитетный verdict</span>
        </button>
        <button
          type="button"
          className="mode-option"
          data-active={mode === "explore"}
          aria-pressed={mode === "explore"}
          onClick={() => chooseMode("explore")}
        >
          <span className="mode-option-title">Исследовать</span>
          <span className="mode-option-hint">свободная задача · HITL · без verdict</span>
        </button>
      </div>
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
            inputMode === "yaml"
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
            <div className="segmented" role="group" aria-label="Формат входа">
              <button
                type="button"
                data-active={inputMode === "task"}
                aria-pressed={inputMode === "task"}
                disabled={mode === "reproduce"}
                title={
                  mode === "reproduce"
                    ? "Reproduce требует analysis.yaml"
                    : "Свободная формулировка задачи"
                }
                onClick={() => setInputMode("task")}
              >
                Задача
              </button>
              <button
                type="button"
                data-active={inputMode === "yaml"}
                aria-pressed={inputMode === "yaml"}
                onClick={() => setInputMode("yaml")}
                title="Готовый analysis.yaml"
              >
                analysis.yaml
              </button>
            </div>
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
            aria-label={
              mode === "reproduce" ? "Запустить воспроизведение" : "Запустить исследование"
            }
          >
            <Icon name="send" size={14} />
            <span className="btn-label">
              {busy ? "Ставлю…" : mode === "reproduce" ? "Воспроизвести" : "Запустить"}
            </span>
          </button>
        </div>
      </form>
      {picker ? <DataPicker onSelect={setDataDir} onClose={() => setPicker(false)} /> : null}
    </div>
  );
}
