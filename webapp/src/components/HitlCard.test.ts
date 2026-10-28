import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { HitlCard } from "./HitlCard";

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
