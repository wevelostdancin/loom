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
                warnings: [
                  "Нужен запиненный референс — иначе pre-flight остановит запуск.",
                ],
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
});
