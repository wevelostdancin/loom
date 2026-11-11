import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { TopicSummary } from "../api/types";

import { Composer } from "./Composer";

function topic(id: string, title: string): TopicSummary {
  return {
    id,
    title,
    question: "",
    created_at: "2026-01-01T00:00:00Z",
    counts: { papers: 0, claims: 0, algorithms: 0, hypotheses: 0 },
  };
}

function render(overrides: Partial<Parameters<typeof Composer>[0]> = {}): string {
  return renderToStaticMarkup(
    createElement(Composer, {
      onSend: async () => null,
      busy: false,
      agentMode: "explore",
      onAgentMode: () => {},
      onTopicId: () => {},
      ...overrides,
    }),
  );
}

describe("composer topic select", () => {
  it("hides the select when there is no topic to join", () => {
    const html = render({ topics: [], topicId: null });

    // A lone "Без темы" option is not a choice: the control stays out.
    expect(html).not.toContain("Тема исследования");
    expect(html).not.toContain("Без темы");
  });

  it("offers the select once a topic exists", () => {
    const html = render({ topics: [topic("t1", "Рис и засуха")] });

    expect(html).toContain("Тема исследования");
    expect(html).toContain("Без темы");
    expect(html).toContain("Рис и засуха");
  });

  it("keeps the select out of an Auto session", () => {
    const html = render({ agentMode: "auto", topics: [topic("t1", "Рис и засуха")] });
    expect(html).not.toContain("Тема исследования");
  });
});
