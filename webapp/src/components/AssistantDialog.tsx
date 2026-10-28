import { useEffect, useState, type ReactNode } from "react";

import { api } from "../api/client";
import type {
  AssistantKind,
  AssistantOutput,
  BiologicalInterpretation,
  ExperimentDesign,
} from "../api/types";
import { Icon } from "./Icons";

function list(items: string[], empty = "—"): ReactNode {
  if (items.length === 0) return <p className="assistant-muted">{empty}</p>;
  return (
    <ul className="assistant-list">
      {items.map((item, index) => (
        <li key={index}>{item}</li>
      ))}
    </ul>
  );
}

function DesignView({ content }: { content: ExperimentDesign }) {
  return (
    <div className="assistant-result">
      <section>
        <h3>Кратко</h3>
        <p>{content.summary || "—"}</p>
        <p className="assistant-hypothesis">
          <strong>Гипотеза:</strong> {content.hypothesis || "—"}
        </p>
      </section>
      <section>
        <h3>Дизайн</h3>
        <p>{content.design_type || "—"}</p>
        {content.groups.length > 0 ? (
          <table className="assistant-table">
            <thead>
              <tr>
                <th>Группа</th>
                <th>Роль</th>
                <th>n</th>
                <th>Заметки</th>
              </tr>
            </thead>
            <tbody>
              {content.groups.map((group, index) => (
                <tr key={index}>
                  <td>{group.name}</td>
                  <td>{group.role}</td>
                  <td>{group.n ?? "—"}</td>
                  <td>{group.notes}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : null}
      </section>
      <section>
        <h3>Контрасты и контроль</h3>
        {list(content.contrasts)}
        {list(content.controls)}
      </section>
      <section>
        <h3>Размер выборки и глубина</h3>
        <p>{content.sample_size_rationale || "—"}</p>
        <p>{content.sequencing_depth || "—"}</p>
        <p>
          <strong>Рандомизация:</strong> {content.randomization || "—"}
        </p>
      </section>
      <section>
        <h3>Конфаундеры и риски</h3>
        {list(content.confounders)}
        {list(content.risks)}
      </section>
      <section>
        <h3>Пайплайн и параметры</h3>
        <p>{content.pipeline ?? "не выбран"}</p>
        {Object.keys(content.parameters).length > 0 ? (
          <pre className="assistant-pre">{JSON.stringify(content.parameters, null, 2)}</pre>
        ) : null}
      </section>
      <section>
        <h3>Оговорки</h3>
        {list(content.caveats)}
      </section>
    </div>
  );
}

function BiologyView({ content }: { content: BiologicalInterpretation }) {
  return (
    <div className="assistant-result">
      <section>
        <h3>Кратко</h3>
        <p>{content.summary || "—"}</p>
      </section>
      <section>
        <h3>Наблюдения</h3>
        {content.key_findings.length === 0 ? (
          <p className="assistant-muted">—</p>
        ) : (
          content.key_findings.map((finding, index) => (
            <div key={index} className="assistant-finding">
              <strong>{finding.finding}</strong>
              <span className="assistant-muted">
                {finding.evidence ? " · " + finding.evidence : ""}
                {finding.confidence ? " · уверенность: " + finding.confidence : ""}
              </span>
            </div>
          ))
        )}
      </section>
      <section>
        <h3>Биологические механизмы (гипотезы)</h3>
        {list(content.biological_mechanisms)}
      </section>
      <section>
        <h3>Пути / процессы</h3>
        {list(content.pathways, "не измерялись в этом прогоне")}
      </section>
      <section>
        <h3>Оговорки</h3>
        {list(content.caveats)}
      </section>
      <section>
        <h3>Что проверить дальше</h3>
        {list(content.next_experiments)}
      </section>
    </div>
  );
}

export function AssistantDialog({
  sessionId,
  initialKind = "design",
  taskText,
  analysisYaml,
  dataDir,
  onClose,
}: {
  sessionId?: string | null;
  initialKind?: AssistantKind;
  taskText?: string | null;
  analysisYaml?: string | null;
  dataDir?: string | null;
  onClose: () => void;
}) {
  const [kind, setKind] = useState<AssistantKind>(initialKind);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<AssistantOutput | null>(null);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.isComposing) onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const run = async () => {
    setError(null);
    if (kind === "biology" && !sessionId) {
      setError("Биологическая интерпретация доступна после запуска анализа.");
      return;
    }
    if (kind === "design" && !question.trim() && !taskText && !analysisYaml) {
      setError("Опишите задачу или вставьте analysis.yaml.");
      return;
    }
    setBusy(true);
    try {
      const body = {
        question: question.trim() || undefined,
        analysis_yaml: analysisYaml || undefined,
        data_dir: dataDir || undefined,
      };
      const output =
        kind === "biology" && sessionId
          ? await api.sessionAssistant(sessionId, "biology", body)
          : sessionId
            ? await api.sessionAssistant(sessionId, "design", {
                ...body,
                task_text: taskText || undefined,
              })
            : await api.assistantDesign({
                ...body,
                task_text: question.trim() || taskText || undefined,
              });
      setResult(output);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  };

  const copy = async () => {
    if (!result) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(result.content, null, 2));
    } catch {
      setError("Не удалось скопировать результат.");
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
      <div
        className="dialog dialog-assistant"
        role="dialog"
        aria-modal="true"
        aria-label="Ассистент"
      >
        <div className="dialog-head">
          Ассистент
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
        </div>
        <div className="dialog-body">
          <div className="segmented" role="group" aria-label="Действие ассистента">
            <button
              type="button"
              data-active={kind === "design"}
              aria-pressed={kind === "design"}
              onClick={() => setKind("design")}
            >
              Дизайн эксперимента
            </button>
            <button
              type="button"
              data-active={kind === "biology"}
              aria-pressed={kind === "biology"}
              disabled={!sessionId}
              onClick={() => setKind("biology")}
            >
              Биологическая интерпретация
            </button>
          </div>
          <p className="settings-help">
            {kind === "design"
              ? "Черновик дизайна: гипотеза, группы, контрасты, контроль, размер выборки. Проверьте assumptions перед запуском."
              : "Интерпретация завершённого прогона: наблюдения отделены от гипотез; пути не выдумываются, если их нет в данных."}
          </p>
          <label className="field assistant-question">
            <span>{kind === "design" ? "Запрос к дизайну" : "Вопрос по результатам"}</span>
            <textarea
              value={question}
              rows={3}
              onChange={(event) => setQuestion(event.target.value)}
              placeholder={
                kind === "design"
                  ? "Например: спланируй сравнение солевого стресса, 3 биореплики, 20M ридов"
                  : "Например: какие гены и процессы стоит проверить дальше?"
              }
            />
          </label>
          {taskText && kind === "design" ? (
            <p className="assistant-muted">Задача сессии: {taskText}</p>
          ) : null}
          {error ? (
            <p className="form-error" role="alert">
              {error}
            </p>
          ) : null}
          <div className="dialog-actions">
            <button type="button" className="btn btn-ghost btn-sm" onClick={onClose}>
              Закрыть
            </button>
            {result ? (
              <button type="button" className="btn btn-sm" onClick={() => void copy()}>
                <Icon name="copy" size={14} /> Копировать JSON
              </button>
            ) : null}
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy}
              onClick={() => void run()}
            >
              {busy ? "Думаю…" : kind === "design" ? "Спроектировать" : "Интерпретировать"}
            </button>
          </div>
          {result ? (
            <div className="assistant-output">
              <div className="assistant-banner">
                <Icon name="alert" size={14} /> Черновик ассистента — проверьте перед публикацией.
              </div>
              {kind === "design" ? (
                <DesignView content={result.content as ExperimentDesign} />
              ) : (
                <BiologyView content={result.content as BiologicalInterpretation} />
              )}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
