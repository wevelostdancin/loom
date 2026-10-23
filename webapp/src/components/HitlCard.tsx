import { useMemo, useState } from "react";

import type { Pending } from "../api/types";
import { candidates } from "../store/appStore";
import { Icon } from "./Icons";

const TITLES: Record<string, string> = {
  pipeline_choice: "Выберите пайплайн",
  plan: "Утвердить план анализа?",
  params: "Утвердить параметры запуска?",
  conclusion: "Утвердить вывод анализа?",
  manual_review: "Нужна ручная проверка",
};

const HINTS: Record<string, string> = {
  pipeline_choice: "Уверенность selector'а ниже порога — решение за вами.",
  plan: "Агент составил план; выполнение начнётся после подтверждения.",
  params: "Проверьте параметры и образцы перед запуском Nextflow.",
  conclusion: "Проверьте итоговый отчёт перед публикацией.",
  manual_review: "Пайплайн требует решения оператора.",
};

function contentText(content: unknown): string {
  if (content == null) return "";
  if (typeof content === "string") return content;
  return JSON.stringify(content, null, 2);
}

export function HitlCard({
  pending,
  busy,
  onApprove,
  onReject,
}: {
  pending: Pending;
  busy: boolean;
  onApprove: (choice?: string) => void;
  onReject: (comment: string) => void;
}) {
  const options = useMemo(() => candidates(pending), [pending]);
  const [choice, setChoice] = useState(options[0] ?? "");
  const [comment, setComment] = useState("");
  const [rejecting, setRejecting] = useState(false);
  const payload = contentText(pending.content);
  const bodyPayload = options.length > 0 ? "" : payload;

  return (
    <section className="hitl" aria-label="Точка утверждения">
      <div className="hitl-head">
        <Icon name="clock" size={16} />
        {TITLES[pending.type] ?? pending.type}
        <span className="chip chip-warn">HITL</span>
      </div>
      <div className="hitl-body">
        {HINTS[pending.type] ?? "Требуется решение оператора."}
        {options.length > 0 ? (
          <div style={{ marginTop: 10, display: "grid", gap: 4 }}>
            {options.map((option) => (
              <label key={option} style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <input
                  type="radio"
                  name={`hitl-${pending.type}`}
                  value={option}
                  checked={choice === option}
                  onChange={() => setChoice(option)}
                />
                <span className="mono">{option}</span>
              </label>
            ))}
          </div>
        ) : null}
        {bodyPayload ? <pre>{bodyPayload}</pre> : null}
      </div>
      {rejecting ? (
        <div className="hitl-choice">
          <textarea
            className="field"
            style={{ minHeight: 64 }}
            placeholder="Комментарий к отклонению (уйдёт агенту как замечание)"
            value={comment}
            onChange={(event) => setComment(event.target.value)}
            aria-label="Комментарий к отклонению"
          />
        </div>
      ) : null}
      <div className="hitl-actions">
        {rejecting ? (
          <>
            <button
              type="button"
              className="btn btn-danger"
              disabled={busy || !comment.trim()}
              onClick={() => onReject(comment)}
            >
              Отправить отклонение
            </button>
            <button type="button" className="btn btn-ghost" onClick={() => setRejecting(false)}>
              Назад
            </button>
          </>
        ) : (
          <>
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy || (options.length > 0 && !choice)}
              onClick={() => onApprove(options.length > 0 ? choice : undefined)}
            >
              <Icon name="check" size={14} /> Утвердить
            </button>
            <button
              type="button"
              className="btn btn-danger"
              disabled={busy}
              onClick={() => setRejecting(true)}
            >
              Отклонить…
            </button>
          </>
        )}
      </div>
    </section>
  );
}
