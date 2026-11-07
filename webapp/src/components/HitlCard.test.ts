import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { Pending } from "../api/types";
import {
  approveContent,
  HitlCard,
  questionAnswers,
  questionsDone,
  readQuestions,
} from "./HitlCard";

describe("HitlCard pipeline choice", () => {
  it("renders candidate readiness warnings from candidate_details", () => {
    const html = renderToStaticMarkup(
      createElement(HitlCard, {
        pending: {
          type: "pipeline_choice",
          content: {
            candidates: ["sarek"],
            candidate_details: [
              {
                name: "sarek",
                warnings: ["Нужен запиненный референс — иначе pre-flight остановит запуск."],
              },
            ],
          },
        },
        busy: false,
        onApprove: () => {},
        onReject: () => {},
      }),
    );

    expect(html).toContain("Нужен запиненный референс");
    expect(html).not.toContain("candidate_details");
  });

  it("shows what the human is asked to do", () => {
    const correction = renderToStaticMarkup(
      createElement(HitlCard, {
        pending: { type: "qc_gate", interaction_type: "correction", content: {} },
        busy: false,
        onApprove: () => {},
        onReject: () => {},
      }),
    );
    expect(correction).toContain("HITL · исправление");

    const approval = renderToStaticMarkup(
      createElement(HitlCard, {
        pending: { type: "plan", interaction_type: "approval", content: {} },
        busy: false,
        onApprove: () => {},
        onReject: () => {},
      }),
    );
    expect(approval).toContain("HITL · подтверждение");
  });

  it("defaults to approval for pending rows that predate the field", () => {
    const legacy = renderToStaticMarkup(
      createElement(HitlCard, {
        pending: { type: "plan", content: {} },
        busy: false,
        onApprove: () => {},
        onReject: () => {},
      }),
    );
    expect(legacy).toContain("HITL · подтверждение");
  });
});

describe("HitlCard admission", () => {
  it("names the admission pause for what it is", () => {
    const html = renderToStaticMarkup(
      createElement(HitlCard, {
        pending: { type: "admission", interaction_type: "choice", content: { options: [] } },
        busy: false,
        onApprove: () => {},
        onReject: () => {},
      }),
    );
    expect(html).toContain("Проверьте данные перед запуском");
    expect(html).toContain("HITL · выбор");
  });
});

function render(pending: Pending): string {
  return renderToStaticMarkup(
    createElement(HitlCard, {
      pending,
      busy: false,
      onApprove: () => {},
      onReject: () => {},
    }),
  );
}

describe("HitlCard interrupted run", () => {
  it("names the pause and always offers the cancel action", () => {
    const html = render({
      type: "interrupted_run",
      interaction_type: "correction",
      content: { run_id: "run-1", state: "running", liveness: "live" },
    });
    expect(html).toContain("Прогон прерван");
    expect(html).toContain("Отменить прогон");
    // A live process is never approved: the card offers no approve action at
    // all (no button, no Y shortcut).
    expect(html).not.toContain('aria-keyshortcuts="Y"');
    expect(html).not.toContain("Утвердить");
  });

  it("offers approve only once the process is confirmed dead", () => {
    const html = render({
      type: "interrupted_run",
      interaction_type: "correction",
      content: { run_id: "run-1", state: "running", liveness: "dead" },
    });
    expect(html).toContain("Продолжить");
    expect(html).toContain('aria-keyshortcuts="Y"');
    expect(html).toContain("Отменить прогон");
  });

  it("treats an unknown or missing liveness as not dead", () => {
    for (const content of [{ liveness: "unknown" }, { liveness: "lock_only" }, {}]) {
      expect(render({ type: "interrupted_run", content })).not.toContain('aria-keyshortcuts="Y"');
    }
  });
});

describe("HitlCard verified without exit code", () => {
  const pending: Pending = {
    type: "verified_without_exit_code",
    interaction_type: "approval",
    content: { run_id: "run-1", state: "verified_without_exit_code", exit_code: null },
  };

  it("offers accepting the unverified exit or cancelling", () => {
    const html = render(pending);
    expect(html).toContain("Выход процесса неизвестен");
    expect(html).toContain("Принять без кода выхода");
    expect(html).toContain("Отменить прогон");
    expect(html).toContain("HITL · подтверждение");
  });

  it("sends the explicit accept body and nothing else", () => {
    expect(approveContent(pending)).toEqual({ accept_unverified_exit: true });
    expect(approveContent({ type: "plan", content: {} })).toEqual({});
  });
});

describe("HitlCard agent question wizard", () => {
  const content = {
    questions: [
      { question: "Какой образец контрольный?", options: ["S1", "S2"], multi_select: false },
      { question: "Сколько реплик?", options: [], multi_select: false },
    ],
  };
  const pending: Pending = {
    type: "agent_question",
    interaction_type: "choice",
    content,
  };

  it("shows one question at a time with a 1 / N pager", () => {
    const html = render(pending);
    expect(html).toContain("Какой образец контрольный?");
    expect(html).not.toContain("Сколько реплик?");
    expect(html).toContain("1 / 2");
    expect(html).toContain('aria-label="Предыдущий вопрос"');
    expect(html).toContain('aria-label="Следующий вопрос"');
    // Only the question body scrolls; the card itself stays fixed.
    expect(html).toContain('data-wizard="true"');
    expect(html).toContain('class="tx-hitl-body"');
    // The free-text answer is a textarea (Shift+Enter breaks a line).
    expect(html).toContain("<textarea");
  });

  it("keeps submit disabled until every question is answered or skipped", () => {
    const questions = readQuestions(content);
    expect(questionsDone(questions, {}, {})).toBe(false);
    expect(questionsDone(questions, { q0: "S1" }, {})).toBe(false);
    expect(questionsDone(questions, { q1: "три" }, {})).toBe(false);
    expect(questionsDone(questions, { q0: "S1" }, { q1: true })).toBe(true);
    expect(questionsDone(questions, { q1: "три" }, { q0: true })).toBe(true);
    // An empty set is not a finished wizard (the card keeps its old gate).
    expect(questionsDone([], {}, {})).toBe(false);
  });

  it("submits exactly the answered drafts as {answers: {qid: value}}", () => {
    const questions = readQuestions(content);
    expect({ answers: questionAnswers(questions, { q0: "S1" }) }).toEqual({
      answers: { q0: "S1" },
    });
    expect({ answers: questionAnswers(questions, { q0: ["S1", "S2"] }) }).toEqual({
      answers: { q0: ["S1", "S2"] },
    });
    expect({
      answers: questionAnswers(questions, { q0: "S1", q1: "три" }),
    }).toEqual({ answers: { q0: "S1", q1: "три" } });
  });

  it("treats an explicit skip as done and omits the skipped question", () => {
    const questions = readQuestions(content);
    const skipped: Record<string, true> = { q1: true };
    expect(questionsDone(questions, { q0: "S1" }, skipped)).toBe(true);
    expect(questionAnswers(questions, { q0: "S1" })).toEqual({ q0: "S1" });
  });

  it("offers the skip control and a disabled submit on the first question", () => {
    const html = render(pending);
    expect(html).toContain("Пропустить");
    expect(html).toMatch(/tx-btn tx-btn-primary" disabled=""/);
  });
});
