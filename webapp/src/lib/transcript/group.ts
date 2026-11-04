/**
 * Transcript 2.0 grouping model.
 *
 * The transcript is not a flat log: consecutive journal events belong to one
 * stage, stages collapse into a header, and gates/verdicts/processes/completion
 * are their own blocks. This module turns `SessionEvent[]` + the folded state
 * into a render-ready `TranscriptItem[]` so the view stays a dumb mapper.
 *
 * Rules (plan §4.2, T3.1):
 * - stable ids from `seq` (a duplicate `seq` is ignored — the journal is
 *   append-only, so a repeat is a replay artefact, not a second event);
 * - durations come from consecutive event timestamps and are omitted when
 *   timestamps are missing or non-monotonic;
 * - unknown kinds are ignored; `pipeline_progress` is summarised by the
 *   process card instead of one row per tick.
 */

import type { Pending, SessionEvent, SessionStatus } from "../../api/types";
import type { FoldResult, ProcessProgress } from "../events";
import { formatClock, plural } from "../format";

/** Status tone of a row or a group. Colour is never the only signal. */
export type ToolStatus = "running" | "done" | "error" | "waiting" | "info" | "warn";

export const TOOL_STATUS_LABEL: Record<ToolStatus, string> = {
  running: "выполняется",
  done: "готово",
  error: "ошибка",
  waiting: "ожидает решения",
  info: "сведения",
  warn: "вмешательство",
};

export interface ToolStep {
  type: "tool";
  id: string;
  seq: number;
  kind: string;
  label: string;
  /** Graph node id this row belongs to (`onOpenGraph` target). */
  node: string | null;
  at: string | null;
  clock: string | null;
  durationSeconds: number | null;
  durationLabel: string | null;
  status: ToolStatus;
  statusLabel: string;
  payload: Record<string, unknown> | null;
  mode: string | null;
}

export interface StageGroupItem {
  type: "stage";
  id: string;
  /** Merge key for consecutive events (`stage:<node>` / `gate:<type>` / …). */
  key: string;
  label: string;
  node: string | null;
  status: ToolStatus;
  statusLabel: string;
  durationSeconds: number | null;
  durationLabel: string | null;
  stepCount: number;
  stepsLabel: string;
  steps: ToolStep[];
  /** Still executing: the sticky "Сейчас" chip points at this group. */
  active: boolean;
}

export interface UserTurnItem {
  type: "user";
  id: string;
  text: string;
  clock: string | null;
}

export interface HitlItem {
  type: "hitl";
  id: string;
  gateType: string;
  pending: Pending;
  clock: string | null;
}

export interface VerdictItem {
  type: "verdict";
  id: string;
  verdict: string;
  interventions: number | null;
  clock: string | null;
}

export interface ProcessesItem {
  type: "processes";
  id: string;
  processes: ProcessProgress[];
  running: number;
  failed: number;
}

export interface CompletionItem {
  type: "completion";
  id: string;
  status: "done" | "failed" | "cancelled" | "refused";
  verdict: string | null;
  durationSeconds: number | null;
  durationLabel: string | null;
  processCount: number;
  error: string | null;
  clock: string | null;
}

export interface ProfileRisk {
  code: string;
  level: string;
  message: string;
}

export interface ProfileOption {
  mode: string;
  description: string;
}

/** The human-readable profile report (docs/agent-auto.md §3.2). */
export interface ProfileItem {
  type: "profile";
  id: string;
  clock: string | null;
  dataDir: string;
  kind: string;
  layout: string;
  nSamples: number;
  readLength: number | null;
  q30: number | null;
  gc: number | null;
  risks: ProfileRisk[];
  options: ProfileOption[];
  summary: string[];
}

export type TranscriptItem =
  | UserTurnItem
  | StageGroupItem
  | HitlItem
  | VerdictItem
  | ProcessesItem
  | CompletionItem
  | ProfileItem;

/** The slice of a session the transcript needs (structurally `SessionSummary`). */
export interface TranscriptSession {
  session_id?: string;
  status: SessionStatus;
  task_text?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

const TERMINAL: ReadonlySet<SessionStatus> = new Set<SessionStatus>([
  "done",
  "failed",
  "cancelled",
  "refused",
]);

function str(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function parseTime(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const value = Date.parse(iso);
  return Number.isNaN(value) ? null : value;
}

function seqKeyOf(event: SessionEvent, index: number): string {
  return Number.isFinite(event.seq) ? String(event.seq) : `idx-${index}`;
}

/** `0.4 s`, `3.2 s`, `42 s`, `2:05` — or `null` when there is no duration. */
export function formatSeconds(seconds: number | null | undefined): string | null {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return null;
  if (seconds < 10) return `${Math.round(seconds * 10) / 10} s`;
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const total = Math.round(seconds);
  const minutes = Math.floor(total / 60);
  return `${minutes}:${String(total % 60).padStart(2, "0")}`;
}

export function stepsLabel(count: number): string {
  return `${count} ${plural(count, "шаг", "шага", "шагов")}`;
}

function clockOf(iso: string | null | undefined): string | null {
  const clock = formatClock(iso);
  return clock ? clock : null;
}

function stepLabel(event: SessionEvent): string | null {
  const payload = event.payload ?? {};
  switch (event.kind) {
    case "stage":
      return `Этап · ${str(payload.node) ?? "?"}`;
    case "agent_step": {
      const mode = str(payload.mode);
      return `Шаг агента · ${str(payload.node) ?? "?"}${mode ? ` (${mode})` : ""}`;
    }
    case "intervention":
      return `Самолечение · ${str(payload.strategy) ?? str(payload.reason) ?? "зарегистрировано"}`;
    case "hitl_pending":
      return `Запрос решения · ${str(payload.type) ?? "?"}`;
    case "error":
      return `Ошибка · ${str(payload.error) ?? str(payload.exit_code) ?? "?"}`;
    default:
      return null;
  }
}

function stepStatus(event: SessionEvent): ToolStatus {
  switch (event.kind) {
    case "error":
      return "error";
    case "intervention":
      return "warn";
    case "hitl_pending":
      return "waiting";
    default:
      return "done";
  }
}

interface StepPoint {
  time: number | null;
  step: ToolStep | null;
  block: StageGroupItem | HitlItem | VerdictItem | ProfileItem;
}

interface Builder {
  blocks: Array<StageGroupItem | HitlItem | VerdictItem | ProfileItem>;
  points: StepPoint[];
  seen: Set<string>;
}

function newStep(event: SessionEvent, key: string): ToolStep {
  const payload = event.payload ?? {};
  const label = stepLabel(event) ?? event.kind;
  const status = stepStatus(event);
  return {
    type: "tool",
    id: `tool-${key}`,
    seq: event.seq,
    kind: event.kind,
    label,
    node: str(payload.node),
    at: event.created_at ?? null,
    clock: clockOf(event.created_at),
    durationSeconds: null,
    durationLabel: null,
    status,
    statusLabel: TOOL_STATUS_LABEL[status],
    payload: Object.keys(payload).length > 0 ? payload : null,
    mode: str(payload.mode),
  };
}

function makeGroup(
  key: string,
  label: string,
  node: string | null,
  seqKey: string,
): StageGroupItem {
  return {
    type: "stage",
    id: `stage-${seqKey}`,
    key,
    label,
    node,
    status: "done",
    statusLabel: TOOL_STATUS_LABEL.done,
    durationSeconds: null,
    durationLabel: null,
    stepCount: 0,
    stepsLabel: stepsLabel(0),
    steps: [],
    active: false,
  };
}

function graphLabel(fold: FoldResult, node: string | null, fallback: string): string {
  if (!node) return fallback;
  const match = fold.graph.nodes.find((item) => item.id === node);
  return match?.label ?? fallback;
}

/**
 * The journal event that produced the current pending gate, if any.
 *
 * The gate from the server snapshot wins; the matching `hitl_pending` event is
 * only used to place the card in the timeline. Resolved gates keep their event
 * row, so the transcript still reads chronologically.
 */
function activeGateKey(events: readonly SessionEvent[], pending: Pending | null): string | null {
  if (!pending) return null;
  const pendingTime = parseTime(pending.created_at);
  let found: string | null = null;
  events.forEach((event, index) => {
    if (event.kind !== "hitl_pending") return;
    const payload = event.payload ?? {};
    if (str(payload.type) !== pending.type) return;
    const eventTime = parseTime(event.created_at);
    if (pendingTime != null && eventTime != null && pendingTime !== eventTime) return;
    found = seqKeyOf(event, index);
  });
  return found;
}

function completionStatus(
  session: TranscriptSession | null,
  fold: FoldResult,
  done: SessionEvent | null,
): CompletionItem["status"] | null {
  const status = session?.status;
  if (status === "done" || status === "failed" || status === "cancelled" || status === "refused") {
    return status;
  }
  if (done) {
    const doneStatus = str((done.payload ?? {}).status);
    if (doneStatus === "cancelled") return "cancelled";
    if (doneStatus === "refused") return "refused";
    if (doneStatus === "failed" || fold.error) return "failed";
    return "done";
  }
  return null;
}

/**
 * Build the render-ready transcript.
 *
 * @param events Journal events in ascending `seq` (duplicates are tolerated).
 * @param fold Folded view of the same events (graph labels, pending gate,
 *   verdict, error, processes).
 * @param session Current session summary; `null` while a session is loading.
 */
function readRisks(value: unknown): ProfileRisk[] {
  if (!Array.isArray(value)) return [];
  const out: ProfileRisk[] = [];
  for (const entry of value) {
    if (!entry || typeof entry !== "object") continue;
    const record = entry as Record<string, unknown>;
    const message = str(record.message);
    if (!message) continue;
    out.push({ code: str(record.code) ?? "risk", level: str(record.level) ?? "info", message });
  }
  return out;
}

function readOptions(value: unknown): ProfileOption[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const record = entry as Record<string, unknown>;
    const mode = str(record.mode);
    const description = str(record.description);
    return mode && description ? [{ mode, description }] : [];
  });
}

function readStrings(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string" && item.length > 0);
}

export function buildTranscript(
  events: readonly SessionEvent[],
  fold: FoldResult,
  session: TranscriptSession | null,
): TranscriptItem[] {
  const builder: Builder = { blocks: [], points: [], seen: new Set<string>() };
  const task = str(session?.task_text);
  const items: TranscriptItem[] = [];
  const gateKey = activeGateKey(events, fold.pending);
  const tailTime = parseTime(session?.updated_at);
  let open: StageGroupItem | null = null;
  let doneEvent: SessionEvent | null = null;
  let verdictText: string | null = null;

  for (const [index, event] of events.entries()) {
    const key = seqKeyOf(event, index);
    if (builder.seen.has(key)) continue;
    builder.seen.add(key);

    const payload = event.payload ?? {};
    const time = parseTime(event.created_at);
    const node = str(payload.node);

    switch (event.kind) {
      case "stage":
      case "agent_step": {
        if (!node) break; // orphan step: nothing to attach it to
        const groupKey = `stage:${node}`;
        if (!open || open.key !== groupKey) {
          const fallback = event.kind === "stage" ? node : `Шаг · ${node}`;
          open = makeGroup(groupKey, graphLabel(fold, node, fallback), node, key);
          builder.blocks.push(open);
        }
        const step = newStep(event, key);
        open.steps.push(step);
        builder.points.push({ time, step, block: open });
        break;
      }
      case "intervention": {
        const step = newStep(event, key);
        if (open) {
          open.steps.push(step);
          builder.points.push({ time, step, block: open });
        } else {
          open = makeGroup(`intervention:${key}`, "Самолечение", null, key);
          open.steps.push(step);
          builder.blocks.push(open);
          builder.points.push({ time, step, block: open });
        }
        break;
      }
      case "hitl_pending": {
        open = null;
        const type = str(payload.type) ?? "manual_review";
        if (key === gateKey) {
          const hitl: HitlItem = {
            type: "hitl",
            id: `hitl-${key}`,
            gateType: type,
            pending: fold.pending ?? { type, content: payload.content ?? null },
            clock: clockOf(event.created_at),
          };
          builder.blocks.push(hitl);
          builder.points.push({ time, step: null, block: hitl });
        } else {
          // Already resolved: keep a chronological row instead of a dead card.
          const group = makeGroup(`gate:${type}:${key}`, "Точка утверждения", null, key);
          group.status = "waiting";
          group.steps.push(newStep(event, key));
          builder.blocks.push(group);
          builder.points.push({ time, step: group.steps[0] ?? null, block: group });
        }
        break;
      }
      case "profile_report": {
        open = null;
        const report = (payload.report ?? {}) as Record<string, unknown>;
        const profile: ProfileItem = {
          type: "profile",
          id: `profile-${key}`,
          clock: clockOf(event.created_at),
          dataDir: str(report.data_dir) ?? "данные",
          kind: str(report.kind) ?? "unknown",
          layout: str(report.layout) ?? "unknown",
          nSamples: num(report.n_samples) ?? 0,
          readLength: num(report.read_length),
          q30: num(report.q30_fraction),
          gc: num(report.gc_fraction),
          risks: readRisks(report.risks),
          options: readOptions(report.options),
          summary: readStrings(report.summary),
        };
        builder.blocks.push(profile);
        builder.points.push({ time, step: null, block: profile });
        break;
      }
      case "verdict": {
        open = null;
        verdictText = str(payload.verdict) ?? "unknown";
        const verdict: VerdictItem = {
          type: "verdict",
          id: `verdict-${key}`,
          verdict: verdictText,
          interventions: num(payload.interventions_count),
          clock: clockOf(event.created_at),
        };
        builder.blocks.push(verdict);
        builder.points.push({ time, step: null, block: verdict });
        break;
      }
      case "error": {
        const step = newStep(event, key);
        if (open) {
          open.steps.push(step);
          builder.points.push({ time, step, block: open });
        } else {
          open = makeGroup(`error:${key}`, "Ошибка", null, key);
          open.steps.push(step);
          builder.blocks.push(open);
          builder.points.push({ time, step, block: open });
        }
        break;
      }
      case "done": {
        open = null;
        doneEvent = event;
        break;
      }
      default:
        // `pipeline_progress` is aggregated into the process card; unknown
        // kinds are ignored rather than rendered as a raw slug.
        break;
    }
  }

  // Durations: each row ends where the next known timestamp begins; the last
  // row falls back to the session's `updated_at`.
  let nextKnown: number | null = tailTime;
  for (let index = builder.points.length - 1; index >= 0; index -= 1) {
    const point = builder.points[index];
    if (!point) continue;
    const { time, step } = point;
    if (step && time != null && nextKnown != null && nextKnown > time) {
      step.durationSeconds = (nextKnown - time) / 1000;
      step.durationLabel = formatSeconds(step.durationSeconds);
    }
    if (time != null) nextKnown = time;
  }

  const lastStage = [...builder.blocks].reverse().find((block) => block.type === "stage");
  const finished = TERMINAL.has(session?.status ?? "running") || doneEvent !== null;

  for (const block of builder.blocks) {
    if (block.type !== "stage") {
      items.push(block);
      continue;
    }
    let start: number | null = null;
    let end: number | null = null;
    for (const step of block.steps) {
      const time = parseTime(step.at);
      if (time != null && (start == null || time < start)) start = time;
      if (time != null && step.durationSeconds != null) {
        const stop = time + step.durationSeconds * 1000;
        if (end == null || stop > end) end = stop;
      }
    }
    if (start != null && end != null && end > start) {
      block.durationSeconds = (end - start) / 1000;
      block.durationLabel = formatSeconds(block.durationSeconds);
    }
    block.stepCount = block.steps.length;
    block.stepsLabel = stepsLabel(block.stepCount);

    const error = block.steps.some((step) => step.status === "error");
    if (error) {
      block.status = "error";
    } else if (block.key.startsWith("gate:")) {
      block.status = "waiting";
    } else if (block.key.startsWith("intervention:")) {
      block.status = "warn";
    } else if (block.key.startsWith("error:")) {
      block.status = "error";
    } else if (block === lastStage && !finished) {
      // A gate pause still belongs to the current stage: same chip, honest word.
      block.status = session?.status === "waiting_hitl" ? "waiting" : "running";
      block.active = true;
    } else {
      block.status = "done";
    }
    block.statusLabel = TOOL_STATUS_LABEL[block.status];
    items.push(block);
  }

  // A gate that only exists in the server snapshot (journal page not loaded
  // yet, or the event predates the replay window) still has to be actionable.
  if (fold.pending && gateKey === null) {
    items.push({
      type: "hitl",
      id: "hitl-pending",
      gateType: fold.pending.type,
      pending: fold.pending,
      clock: clockOf(fold.pending.created_at),
    });
  }

  const completion = completionStatus(session, fold, doneEvent);
  if (fold.processes.length > 0) {
    const running = fold.processes.filter((item) =>
      ["running", "submitted"].includes(item.status),
    ).length;
    const failed = fold.processes.filter(
      (item) => item.status === "failed" || item.status === "error",
    ).length;
    items.push({
      type: "processes",
      id: "processes",
      processes: fold.processes,
      running,
      failed,
    });
  }

  if (completion) {
    const started = parseTime(session?.created_at) ?? builder.points[0]?.time ?? null;
    const ended =
      parseTime(session?.updated_at) ??
      [...builder.points].reverse().find((point) => point.time != null)?.time ??
      null;
    const durationSeconds =
      started != null && ended != null && ended > started ? (ended - started) / 1000 : null;
    items.push({
      type: "completion",
      id: `completion-${doneEvent ? seqKeyOf(doneEvent, 0) : (session?.status ?? "done")}`,
      status: completion,
      verdict: fold.verdict?.verdict ?? verdictText,
      durationSeconds,
      durationLabel: formatSeconds(durationSeconds),
      processCount: fold.processes.length,
      error: fold.error,
      clock: clockOf(session?.updated_at),
    });
  }

  return task
    ? [{ type: "user", id: "user-turn", text: task, clock: clockOf(session?.created_at) }, ...items]
    : items;
}

/** The stage group the "Сейчас" chip should point at, if any. */
export function activeStage(items: readonly TranscriptItem[]): StageGroupItem | null {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (item?.type === "stage" && item.active) return item;
  }
  return null;
}
