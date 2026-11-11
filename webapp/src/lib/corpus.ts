/**
 * Corpus shaping for the Explore home and the session panel (spec §4.1, §4.2).
 *
 * The API hands back typed payloads as plain JSON; everything the screens show
 * about a row — its title, the locator it came from, its counter line — is
 * derived here so the components stay presentational.
 */

import type { CorpusEntity, TopicCounts, TopicSummary } from "../api/types";
import { plural } from "./format";

const EMPTY_COUNTS: TopicCounts = { papers: 0, claims: 0, algorithms: 0, hypotheses: 0 };

/** Kinds a corpus pane can filter to, in reading order. */
export const CORPUS_FILTERS: { kind: "all" | "paper" | "claim" | "algorithm"; label: string }[] = [
  { kind: "all", label: "Всё" },
  { kind: "paper", label: "Статьи" },
  { kind: "claim", label: "Утверждения" },
  { kind: "algorithm", label: "Алгоритмы" },
];

/** Section order of the corpus pane: what was read, what it says, what ran. */
const SECTION_LABELS: Record<string, string> = {
  paper: "Статьи",
  claim: "Утверждения",
  dataset: "Данные",
  method: "Методы",
  algorithm: "Алгоритмы",
  hypothesis: "Гипотезы",
  experiment_note: "Эксперименты",
};

export interface CorpusRow {
  id: string;
  title: string;
  locator: string | null;
  /** Free-form secondary text: a quote, an accession, a status word. */
  note: string | null;
}

export interface CorpusSection {
  kind: string;
  label: string;
  rows: CorpusRow[];
}

function text(payload: Record<string, unknown>, key: string): string {
  const value = payload[key];
  return typeof value === "string" ? value.trim() : "";
}

/** Add the counters of every topic: the corpus block of the home screen. */
export function corpusTotals(topics: readonly TopicSummary[]): TopicCounts {
  const totals = { ...EMPTY_COUNTS };
  for (const topic of topics) {
    totals.papers += topic.counts?.papers ?? 0;
    totals.claims += topic.counts?.claims ?? 0;
    totals.algorithms += topic.counts?.algorithms ?? 0;
    totals.hypotheses += topic.counts?.hypotheses ?? 0;
  }
  return totals;
}

function joinCounts(counts: TopicCounts, keys: (keyof TopicCounts)[]): string {
  const nouns: Record<keyof TopicCounts, [string, string, string]> = {
    papers: ["статья", "статьи", "статей"],
    claims: ["утверждение", "утверждения", "утверждений"],
    algorithms: ["алгоритм", "алгоритма", "алгоритмов"],
    hypotheses: ["гипотеза", "гипотезы", "гипотез"],
  };
  return keys.map((key) => `${counts[key]} ${plural(counts[key], ...nouns[key])}`).join(" · ");
}

/** The corpus counter block: papers, claims and algorithms (spec §4.1). */
export function corpusLine(counts: TopicCounts): string {
  return joinCounts(counts, ["papers", "claims", "algorithms"]);
}

/**
 * A topic card's line: the corpus plus the hypotheses it carries.
 *
 * Zero counters are hidden: "0 статей" on every card is noise, and an empty
 * line is better than a line that says nothing (spec §4.1).
 */
export function topicLine(counts: TopicCounts): string {
  const keys = (["papers", "claims", "algorithms", "hypotheses"] as const).filter(
    (key) => counts[key] > 0,
  );
  return keys.length > 0 ? joinCounts(counts, [...keys]) : "";
}

/** The row title: the entity's own name, never its id when a name exists. */
export function entityTitle(entity: CorpusEntity): string {
  const payload = entity.payload ?? {};
  const title =
    text(payload, "title") ||
    text(payload, "name") ||
    text(payload, "text") ||
    text(payload, "description");
  return title || entity.id;
}

/**
 * Where the row came from: a paper id, a section locator, an artifact path.
 * A hypothesis has no locator — its status is its own line.
 */
export function entityLocator(entity: CorpusEntity): string | null {
  const payload = entity.payload ?? {};
  if (entity.kind === "paper") {
    const pmid = text(payload, "pmid");
    if (pmid) return `PMID ${pmid}`;
    const doi = text(payload, "doi");
    return doi ? `doi:${doi}` : null;
  }
  if (entity.kind === "algorithm") return text(payload, "artifact_path") || null;
  if (entity.kind === "dataset") return text(payload, "accession") || null;
  return (
    text(payload, "locator") || text(payload, "run_id") || text(payload, "artifact_path") || null
  );
}

type HypothesisTone = "run" | "ok" | "err" | "wait";

const OPEN_HYPOTHESIS: { label: string; tone: HypothesisTone } = { label: "открыта", tone: "run" };

const HYPOTHESIS_STATUS: Record<string, { label: string; tone: HypothesisTone }> = {
  open: OPEN_HYPOTHESIS,
  supported: { label: "подтверждена", tone: "ok" },
  refuted: { label: "опровергнута", tone: "err" },
  // Not a verdict: the hypothesis waits for a human decision.
  blocked: { label: "заблокирована", tone: "wait" },
};

/** A hypothesis status is a statement about the hypothesis, not a verdict. */
export function hypothesisStatus(value: unknown): { label: string; tone: HypothesisTone } {
  return HYPOTHESIS_STATUS[typeof value === "string" ? value : "open"] ?? OPEN_HYPOTHESIS;
}

export interface HypothesisDetails {
  /** One-line statistics trace: test, n, padj or p, effect size. */
  statistics: string | null;
  confounders: string | null;
  negativeControl: string | null;
  note: string | null;
  /** Why a blocked hypothesis waits for a human; null for every other status. */
  blockedReason: string | null;
  /** Corpus entity ids the hypothesis rests on. */
  evidence: string[];
}

function scalarText(value: unknown): string | null {
  if (typeof value === "string") return value.trim() || null;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return null;
}

/** Confounders are recorded as a list or as one string; both read as one line. */
function listText(value: unknown): string | null {
  if (Array.isArray(value)) {
    const items = value
      .map((item) => (typeof item === "string" ? item.trim() : ""))
      .filter(Boolean);
    return items.length > 0 ? items.join(", ") : null;
  }
  return scalarText(value);
}

/**
 * The audit trail of a hypothesis (spec §8.2): what decided it, not just that
 * it was decided. A supported/refuted status without these numbers is a guess.
 */
export function hypothesisDetails(
  payload: Record<string, unknown> | null | undefined,
): HypothesisDetails {
  const body = payload ?? {};
  const statistics =
    body.statistics && typeof body.statistics === "object"
      ? (body.statistics as Record<string, unknown>)
      : null;
  const parts: string[] = [];
  if (statistics) {
    const test = scalarText(statistics.test);
    if (test) parts.push(`test=${test}`);
    const n = statistics.n;
    if (typeof n === "number" && Number.isFinite(n)) parts.push(`n=${n}`);
    const padj = statistics.padj;
    const p = statistics.p_value;
    if (typeof padj === "number" && Number.isFinite(padj)) parts.push(`padj=${padj}`);
    else if (typeof p === "number" && Number.isFinite(p)) parts.push(`p=${p}`);
    const effect = scalarText(statistics.effect_size);
    if (effect) parts.push(`effect=${effect}`);
  }
  const links = Array.isArray(body.links)
    ? body.links.filter((item): item is string => typeof item === "string" && item.length > 0)
    : [];
  return {
    statistics: parts.length > 0 ? parts.join(" · ") : null,
    confounders: statistics ? listText(statistics.confounders_checked) : null,
    negativeControl: statistics ? scalarText(statistics.negative_control) : null,
    note: scalarText(body.note),
    blockedReason: scalarText(body.blocked_reason),
    evidence: links,
  };
}

/** Group entities into sections, papers first; empty kinds take no space. */
export function corpusSections(entities: readonly CorpusEntity[]): CorpusSection[] {
  const order = [
    "paper",
    "claim",
    "dataset",
    "method",
    "algorithm",
    "hypothesis",
    "experiment_note",
  ];
  const groups = new Map<string, CorpusRow[]>();
  for (const entity of entities) {
    const rows = groups.get(entity.kind) ?? [];
    const payload = entity.payload ?? {};
    rows.push({
      id: entity.id,
      title: entityTitle(entity),
      locator: entityLocator(entity),
      note:
        entity.kind === "claim"
          ? text(payload, "quote") || null
          : entity.kind === "hypothesis"
            ? hypothesisStatus(payload.status).label
            : null,
    });
    groups.set(entity.kind, rows);
  }
  return order
    .filter((kind) => groups.has(kind))
    .map((kind) => ({ kind, label: SECTION_LABELS[kind] ?? kind, rows: groups.get(kind) ?? [] }));
}
