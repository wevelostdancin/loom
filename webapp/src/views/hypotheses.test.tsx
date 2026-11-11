import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { CorpusEntity } from "../api/types";
import { HypothesesPane } from "./ExploreSessionPanel";

function hypothesis(payload: Record<string, unknown>): CorpusEntity {
  return {
    id: "hyp-1",
    kind: "hypothesis",
    topic_id: "topic-1",
    session_id: "session-1",
    created_at: "2026-11-01T10:00:00Z",
    payload,
  };
}

const SUPPORTED = hypothesis({
  text: "Солевой стресс запускает OsNAC9-зависимую программу",
  status: "supported",
  links: ["c-claim-1", "c-paper-1"],
  note: "Эффект воспроизведён на двух выборках.",
  statistics: {
    test: "Welch t-test",
    n: 12,
    padj: 0.004,
    effect_size: "log2FC=1.4",
    confounders_checked: ["партия", "время сбора"],
    negative_control: "необработанные растения",
  },
});

function render(entity: CorpusEntity, criticReviewed = false): string {
  return renderToStaticMarkup(
    createElement(HypothesesPane, {
      entities: [entity],
      state: "ready",
      criticReviewed,
    }),
  );
}

describe("hypothesis cards", () => {
  it("shows the status, the statistics line and the audit trail", () => {
    const html = render(SUPPORTED);

    expect(html).toContain("Солевой стресс запускает OsNAC9-зависимую программу");
    expect(html).toContain("подтверждена");
    expect(html).toContain("test=Welch t-test");
    expect(html).toContain("n=12");
    expect(html).toContain("padj=0.004");
    expect(html).toContain("effect=log2FC=1.4");
    expect(html).toContain("Конфаундеры: партия, время сбора");
    expect(html).toContain("Негативный контроль: необработанные растения");
    expect(html).toContain("Эффект воспроизведён на двух выборках.");
  });

  it("renders the evidence ids as chips", () => {
    const html = render(SUPPORTED);
    expect(html).toContain("c-claim-1");
    expect(html).toContain("c-paper-1");
    expect(html).toContain("Доказательства гипотезы");
  });

  it("adds the critic badge only when the session fact says reviewed", () => {
    expect(render(SUPPORTED, true)).toContain("проверено критиком");
    expect(render(SUPPORTED, false)).not.toContain("проверено критиком");
  });

  it("keeps an open hypothesis honest: no statistics line", () => {
    const html = render(hypothesis({ text: "Проверить осмос", status: "open" }));
    expect(html).toContain("открыта");
    expect(html).not.toContain("test=");
    expect(html).not.toContain("Конфаундеры:");
  });

  it("shows a blocked hypothesis with the reason it waits on", () => {
    const html = render(
      hypothesis({
        text: "Проверить осмос",
        status: "blocked",
        blocked_reason: "нужен доступ к закрытой базе",
      }),
    );

    expect(html).toContain("заблокирована");
    expect(html).toContain("Заблокирована: нужен доступ к закрытой базе");
    expect(html).not.toContain("test="); // a blocker is not a verdict
  });
});
