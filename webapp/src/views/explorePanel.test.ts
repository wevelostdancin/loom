import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { CorpusEntity } from "../api/types";
import { EXPLORE_TABS } from "../components/Header";
import { corpusSections } from "../lib/corpus";
import { EXPLORE_TAB_KEYS } from "../lib/mode";
import { getState } from "../store/appStore";
import { ExploreSessionPanel, RESEARCH_REPORT_EMPTY } from "./ExploreSessionPanel";

function entity(kind: string, payload: Record<string, unknown>): CorpusEntity {
  return {
    id: `e-${kind}`,
    kind,
    topic_id: "topic-1",
    session_id: "session-1",
    created_at: "2026-11-01T10:00:00Z",
    payload,
  };
}

describe("explore session panel", () => {
  it("adds corpus, hypotheses, artifacts, journal and the research report", () => {
    expect(EXPLORE_TABS.map((item) => item.key)).toEqual([
      "transcript",
      "corpus",
      "hypotheses",
      "artifacts",
      "journal",
      "report",
    ]);
    expect(EXPLORE_TABS.map((item) => item.label)).toEqual([
      "Ход",
      "Корпус",
      "Гипотезы",
      "Артефакты",
      "Журнал",
      "Отчёт",
    ]);
  });

  it("renders the corpus with its locators", () => {
    const sections = corpusSections([
      entity("paper", { title: "Rice under salt", pmid: "123456" }),
      entity("claim", { text: "OsNAC9 improves yield", locator: "section:Methods#p3" }),
      entity("algorithm", { name: "deseq-rice", artifact_path: "runs/s1/algo.py" }),
    ]);
    const rows = sections.flatMap((section) => section.rows);
    expect(rows.map((row) => row.locator)).toEqual([
      "PMID 123456",
      "section:Methods#p3",
      "runs/s1/algo.py",
    ]);
  });

  it("says why the report is empty instead of rendering a blank page", () => {
    expect(RESEARCH_REPORT_EMPTY).toMatch(/корпус/i);
  });

  it("keeps the store's Explore pane list in sync with the header tabs", () => {
    expect(EXPLORE_TABS.map((item) => item.key)).toEqual(EXPLORE_TAB_KEYS);
  });

  it("renders the chat instead of an empty panel for a tab it does not own", () => {
    // The cost view of a previous Auto analysis is not an Explore pane; the
    // panel must never leave the content column blank (spec §4.2).
    const html = renderToStaticMarkup(
      createElement(ExploreSessionPanel, {
        state: getState(),
        tab: "cost",
        chat: createElement("p", null, "transcript-marker"),
      }),
    );

    expect(html).toContain("transcript-marker");
    expect(html).not.toContain("esp");
  });
});
