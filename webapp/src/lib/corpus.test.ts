import { describe, expect, it } from "vitest";

import type { CorpusEntity, TopicSummary } from "../api/types";
import {
  corpusLine,
  corpusSections,
  corpusTotals,
  entityLocator,
  entityTitle,
  hypothesisStatus,
  topicLine,
} from "./corpus";

function entity(kind: string, payload: Record<string, unknown>, id = `e-${kind}`): CorpusEntity {
  return {
    id,
    kind,
    topic_id: "topic-1",
    session_id: "session-1",
    created_at: "2026-11-01T10:00:00Z",
    payload,
  };
}

function topic(id: string, counts: Partial<TopicSummary["counts"]> = {}): TopicSummary {
  return {
    id,
    title: `Тема ${id}`,
    question: "",
    created_at: "2026-11-01T10:00:00Z",
    counts: { papers: 0, claims: 0, algorithms: 0, hypotheses: 0, ...counts },
  };
}

describe("corpus totals", () => {
  it("adds the counters of every topic", () => {
    const totals = corpusTotals([
      topic("a", { papers: 2, claims: 5, algorithms: 1, hypotheses: 3 }),
      topic("b", { papers: 1, claims: 2, algorithms: 0, hypotheses: 1 }),
    ]);
    expect(totals).toEqual({ papers: 3, claims: 7, algorithms: 1, hypotheses: 4 });
  });

  it("starts at zero without topics", () => {
    expect(corpusTotals([])).toEqual({ papers: 0, claims: 0, algorithms: 0, hypotheses: 0 });
  });

  it("writes the counters in Russian with the right plural form", () => {
    expect(corpusLine({ papers: 1, claims: 2, algorithms: 5, hypotheses: 0 })).toBe(
      "1 статья · 2 утверждения · 5 алгоритмов",
    );
    expect(topicLine({ papers: 3, claims: 11, algorithms: 1, hypotheses: 2 })).toBe(
      "3 статьи · 11 утверждений · 1 алгоритм · 2 гипотезы",
    );
  });
});

describe("corpus entity rows", () => {
  it("titles an entity by its own payload", () => {
    expect(
      entityTitle(entity("paper", { title: "Rice under salt", authors: [], year: 2024 })),
    ).toBe("Rice under salt");
    expect(entityTitle(entity("claim", { text: "OsNAC9 improves yield", locator: "p2" }))).toBe(
      "OsNAC9 improves yield",
    );
    expect(
      entityTitle(
        entity("algorithm", {
          name: "deseq-rice",
          description: "DESeq2 wrapper",
          artifact_path: "runs/s1/a.py",
        }),
      ),
    ).toBe("deseq-rice");
    expect(entityTitle(entity("hypothesis", { text: "Salt tolerance is OsNAC9-driven" }))).toBe(
      "Salt tolerance is OsNAC9-driven",
    );
    expect(
      entityTitle(entity("dataset", { description: "GEO GSE1234", accession: "GSE1234" })),
    ).toBe("GEO GSE1234");
    // An unknown kind is data, not a crash: the id keeps the row identifiable.
    expect(entityTitle(entity("mystery", { id: "e-mystery" }))).toBe("e-mystery");
  });

  it("gives every row its locator: a paper id, a section, an artifact", () => {
    expect(entityLocator(entity("paper", { title: "A", pmid: "123456" }))).toBe("PMID 123456");
    expect(entityLocator(entity("paper", { title: "B", doi: "10.1038/s41586" }))).toBe(
      "doi:10.1038/s41586",
    );
    expect(entityLocator(entity("claim", { text: "x", locator: "section:Methods#p3" }))).toBe(
      "section:Methods#p3",
    );
    expect(
      entityLocator(entity("algorithm", { name: "a", artifact_path: "runs/s1/algo.py" })),
    ).toBe("runs/s1/algo.py");
    expect(entityLocator(entity("hypothesis", { text: "h" }))).toBeNull();
  });

  it("groups the corpus into sections with papers first", () => {
    const sections = corpusSections([
      entity("algorithm", { name: "a", artifact_path: "runs/s1/a.py" }),
      entity("paper", { title: "P", pmid: "1" }),
      entity("claim", { text: "C", locator: "p1" }),
    ]);
    expect(sections.map((section) => section.kind)).toEqual(["paper", "claim", "algorithm"]);
    expect(sections[0]?.rows[0]).toMatchObject({ title: "P", locator: "PMID 1" });
    // Empty kinds take no space on the screen.
    expect(corpusSections([entity("paper", { title: "P" })]).map((s) => s.kind)).toEqual(["paper"]);
  });

  it("names the status of a hypothesis, never a verdict", () => {
    expect(hypothesisStatus("open")).toEqual({ label: "открыта", tone: "run" });
    expect(hypothesisStatus("supported")).toEqual({ label: "подтверждена", tone: "ok" });
    expect(hypothesisStatus("refuted")).toEqual({ label: "опровергнута", tone: "err" });
    expect(hypothesisStatus(undefined)).toEqual({ label: "открыта", tone: "run" });
  });
});
