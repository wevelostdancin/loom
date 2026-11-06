import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { Pending } from "../api/types";
import { approveContent, HitlCard } from "./HitlCard";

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
