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
  /** Graph node id this row belongs to (stage ledger grouping). */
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

/** Human labels for the agent's tools (docs/agent-auto.md §6). */
const TOOL_LABEL: Record<string, string> = {
  list_dir: "Список файлов",
  read_file: "Чтение файла",
  glob: "Поиск файлов",
  write_file: "Запись файла",
  // The current plan tools: a run is planned and read back, never driven by hand.
  run_plan: "Запуск плана",
  read_run: "Чтение прогона",
};

function toolLabel(tool: string): string {
  return TOOL_LABEL[tool] ?? tool;
}

function clipText(value: unknown, limit: number): string {
  return typeof value === "string" ? value.slice(0, limit) : "";
}

/** Compact "key=value" summary of a tool call; long paths keep their tail. */
export function formatArguments(args: Record<string, unknown> | null): string {
  if (!args) return "";
  const parts: string[] = [];
  for (const [key, value] of Object.entries(args)) {
    if (value === null || value === undefined || value === "") continue;
    if (typeof value === "string") {
      const text = value.length > 64 ? "…" + value.slice(-61) : value;
      parts.push(key + "=" + text);
    } else if (typeof value === "object") {
      parts.push(key + "=" + JSON.stringify(value).slice(0, 80));
    } else {
      parts.push(key + "=" + String(value));
    }
    if (parts.length === 4) break;
  }
  return parts.join(" · ");
}

/** One tool call of the agent chain, with why it ran and what came back. */
export interface AgentStep {
  type: "agent-step";
  id: string;
  seq: number;
  at: string | null;
  clock: string | null;
  durationSeconds: number | null;
  durationLabel: string | null;
  tool: string;
  label: string;
  /** The model's own words before the call (§11: the "why" of a step). */
  thought: string;
  /** The provider-side reasoning behind the call, when the model exposes it. */
  thinking: string;
  args: string;
  /** The raw call arguments, for the per-tool renderers (bash, code, paths). */
  arguments: Record<string, unknown> | null;
  observation: string;
  /** Workspace-relative files the call produced (a plot is one of them). */
  artifacts: string[];
  status: ToolStatus;
  statusLabel: string;
}

/** A run of consecutive agent steps: the loop's live chain. */
export interface AgentItem {
  type: "agent";
  id: string;
  label: string;
  status: ToolStatus;
  statusLabel: string;
  durationSeconds: number | null;
  durationLabel: string | null;
  stepCount: number;
  stepsLabel: string;
  steps: AgentStep[];
  /** Still working: the chain shows a "думает" row until the session ends. */
  active: boolean;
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

/** The assistant's final answer: a normal chat message, not a report. */
export interface AssistantItem {
  type: "assistant";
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
  | AssistantItem
  | StageGroupItem
  | AgentItem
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

/** Events that belong to a step already on screen and must not end its chain. */
const CHAIN_NEUTRAL: ReadonlySet<string> = new Set(["pipeline_progress"]);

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

/** Human label of one journal event; exported for the Explore journal pane. */
export function stepLabel(event: SessionEvent): string | null {
  const payload = event.payload ?? {};
  switch (event.kind) {
    case "stage":
      return `Этап · ${str(payload.node) ?? "?"}`;
    case "agent_step": {
      if (str(payload.tool)) return `Инструмент · ${str(payload.tool)}`;
      if (str(payload.action) === "final") return "Финальный ответ";
      const mode = str(payload.mode);
      return `Шаг агента · ${str(payload.node) ?? "?"}${mode ? ` (${mode})` : ""}`;
    }
    case "intervention":
      return `Самолечение · ${str(payload.strategy) ?? str(payload.reason) ?? "зарегистрировано"}`;
    case "hitl_pending":
      return `Запрос решения · ${str(payload.type) ?? "?"}`;
    case "corpus_summary":
      // §8.4: the closing summary is what the session fixed in the corpus (or
      // the explicit "не удалось зафиксировать" line).
      return str(payload.text) ?? "сводка вложений недоступна";
    case "error":
      return `Ошибка · ${str(payload.error) ?? str(payload.exit_code) ?? "?"}`;
    case "warning":
      return `Предупреждение · ${str(payload.code) ?? str(payload.message) ?? "?"}`;
    case "recovery_started":
      return `Восстановление · ${str(payload.runtime) ?? "сессия"}`;
    case "recovery_adopted":
      return "Прогоны прошлого запуска приняты";
    case "recovery_resumed":
      return "Восстановление продолжено";
    case "recovery_hitl":
      return `Восстановление остановлено · ${str(payload.reason) ?? "?"}`;
    case "assistant":
      return "Ответ агента";
    case "plan_compiled":
      return "План собран";
    case "done":
      return "Завершение";
    case "pipeline_progress":
      return `Процесс · ${str(payload.process) ?? "?"}`;
    default:
      return null;
  }
}

function stepStatus(event: SessionEvent): ToolStatus {
  switch (event.kind) {
    case "error":
      return "error";
    case "intervention":
    case "warning":
      return "warn";
    case "hitl_pending":
      return "waiting";
    case "corpus_summary":
      return "info";
    case "recovery_started":
    case "recovery_adopted":
    case "recovery_resumed":
    case "recovery_hitl":
      return "info";
    default:
      return "done";
  }
}

type BlockItem = StageGroupItem | AgentItem | HitlItem | VerdictItem | ProfileItem | AssistantItem;

interface StepPoint {
  time: number | null;
  step: ToolStep | AgentStep | null;
  block: BlockItem;
}

interface Builder {
  blocks: BlockItem[];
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

function newAgentStep(event: SessionEvent, key: string, tool: string): AgentStep {
  const payload = event.payload ?? {};
  const rationale = clipText(payload.rationale, 4_000).trim();
  const thinking = clipText(payload.thinking, 8_000).trim();
  const observation = clipText(payload.observation, 4_000).trim();
  const args =
    payload.arguments && typeof payload.arguments === "object"
      ? (payload.arguments as Record<string, unknown>)
      : null;
  const artifacts = Array.isArray(payload.artifacts)
    ? payload.artifacts.filter(
        (item): item is string => typeof item === "string" && item.length > 0,
      )
    : [];
  const outcome = str(payload.outcome);
  const status: ToolStatus = outcome === "error" ? "error" : "done";
  return {
    type: "agent-step",
    id: "agent-step-" + key,
    seq: event.seq,
    at: event.created_at ?? null,
    clock: clockOf(event.created_at),
    durationSeconds: null,
    durationLabel: null,
    tool,
    label: toolLabel(tool),
    thought: rationale,
    thinking,
    args: formatArguments(args),
    arguments: args,
    observation,
    artifacts,
    status,
    statusLabel: TOOL_STATUS_LABEL[status],
  };
}

function makeAgent(seqKey: string): AgentItem {
  return {
    type: "agent",
    id: "agent-" + seqKey,
    label: "Агент",
    status: "running",
    statusLabel: TOOL_STATUS_LABEL.running,
    durationSeconds: null,
    durationLabel: null,
    stepCount: 0,
    stepsLabel: stepsLabel(0),
    steps: [],
    active: false,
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
interface Span {
  start: number | null;
  end: number | null;
}

/** First and last known moment of a block, from its rows' durations. */
function spanOf(steps: ReadonlyArray<{ at: string | null; durationSeconds: number | null }>): Span {
  let start: number | null = null;
  let end: number | null = null;
  for (const step of steps) {
    const time = parseTime(step.at);
    if (time != null && (start == null || time < start)) start = time;
    if (time != null && step.durationSeconds != null) {
      const stop = time + step.durationSeconds * 1000;
      if (end == null || stop > end) end = stop;
    }
  }
  return { start, end };
}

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
  let openAgent: AgentItem | null = null;
  let doneEvent: SessionEvent | null = null;
  let verdictText: string | null = null;

  for (const [index, event] of events.entries()) {
    const key = seqKeyOf(event, index);
    if (builder.seen.has(key)) continue;
    builder.seen.add(key);

    const payload = event.payload ?? {};
    const time = parseTime(event.created_at);
    const node = str(payload.node);
    // The loop's final step is the assistant's answer, not a tool row: a chat
    // reply belongs in the conversation, not in the tool chain.
    if (event.kind === "agent_step" && str(payload.action) === "final") {
      const text = str(payload.final) ?? str(payload.rationale);
      if (text) {
        open = null;
        openAgent = null;
        builder.blocks.push({
          type: "assistant",
          id: `assistant-${key}`,
          text,
          clock: clockOf(event.created_at),
        });
        continue;
      }
    }
    // The chain is a run of consecutive agent steps; a progress tick belongs
    // to the step that is running, so it must not split the chain in two.
    if (event.kind !== "agent_step" && !CHAIN_NEUTRAL.has(event.kind)) openAgent = null;

    switch (event.kind) {
      case "agent_step": {
        const tool = str(payload.tool);
        if (!tool) {
          // A legacy graph node reported as an agent step (generate/execute):
          // it belongs to the stage ledger, not to the tool chain.
          if (!node) break;
          const groupKey = `stage:${node}`;
          if (!open || open.key !== groupKey) {
            const fallback = str(payload.action) === "final" ? "Финальный ответ" : `Шаг · ${node}`;
            open = makeGroup(groupKey, graphLabel(fold, node, fallback), node, key);
            builder.blocks.push(open);
          }
          const step = newStep(event, key);
          open.steps.push(step);
          builder.points.push({ time, step, block: open });
          break;
        }
        open = null;
        if (!openAgent) {
          openAgent = makeAgent(key);
          builder.blocks.push(openAgent);
        }
        const agentStep = newAgentStep(event, key, tool);
        // One model turn declares a batch of calls with the same commentary
        // ("Сначала посмотрю…"): the text belongs to the turn, not to each
        // call, so it is shown once instead of repeated above every row.
        const previous = openAgent.steps.at(-1);
        if (previous && previous.thought === agentStep.thought) agentStep.thought = "";
        if (previous && previous.thinking === agentStep.thinking) agentStep.thinking = "";
        openAgent.steps.push(agentStep);
        builder.points.push({ time, step: agentStep, block: openAgent });
        break;
      }
      case "stage": {
        if (!node) break; // orphan step: nothing to attach it to
        const groupKey = `stage:${node}`;
        if (!open || open.key !== groupKey) {
          open = makeGroup(groupKey, graphLabel(fold, node, node), node, key);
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
      case "warning": {
        // A warning is a fact about the run (a lost exit code, an applied
        // intervention that was not applied): it belongs to the open stage, or
        // to its own block when nothing else is running.
        const step = newStep(event, key);
        if (open) {
          open.steps.push(step);
          builder.points.push({ time, step, block: open });
        } else {
          open = makeGroup(`warning:${key}`, "Предупреждение", null, key);
          open.steps.push(step);
          builder.blocks.push(open);
          builder.points.push({ time, step, block: open });
        }
        break;
      }
      case "recovery_started":
      case "recovery_adopted":
      case "recovery_resumed":
      case "recovery_hitl": {
        // The recovery narrative (spec §4.6) is one block: a restart is one
        // story, not four unrelated rows.
        const groupKey = "recovery:session";
        if (!open || open.key !== groupKey) {
          open = makeGroup(groupKey, "Восстановление", null, key);
          builder.blocks.push(open);
        }
        const step = newStep(event, key);
        open.steps.push(step);
        builder.points.push({ time, step, block: open });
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
      case "corpus_summary": {
        // §8.4: the closing attachment summary is its own block, so the
        // operator sees what the session fixed even when nothing else ran.
        open = null;
        const summary = makeGroup(`summary:${key}`, "Итог сессии", null, key);
        summary.status = "info";
        summary.steps.push(newStep(event, key));
        builder.blocks.push(summary);
        builder.points.push({ time, step: summary.steps[0] ?? null, block: summary });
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
  const lastAgent = [...builder.blocks].reverse().find((block) => block.type === "agent");
  const finished = TERMINAL.has(session?.status ?? "running") || doneEvent !== null;

  for (const block of builder.blocks) {
    if (block.type === "agent") {
      const span = spanOf(block.steps);
      if (span.start != null && span.end != null && span.end > span.start) {
        block.durationSeconds = (span.end - span.start) / 1000;
        block.durationLabel = formatSeconds(block.durationSeconds);
      }
      block.stepCount = block.steps.length;
      block.stepsLabel = stepsLabel(block.stepCount);
      const failed = block.steps.some((step) => step.status === "error");
      if (block === lastAgent && !finished) {
        // The loop recovers from a failed tool call (that is the design), so a
        // live chain is never labelled "error" while it still runs.
        block.status = session?.status === "waiting_hitl" ? "waiting" : "running";
        block.active = block.status === "running";
      } else if (failed && (session?.status === "failed" || session?.status === "cancelled")) {
        // A recovered tool error inside a finished run is a row, not a verdict:
        // only a run that actually failed labels the whole chain.
        block.status = "error";
      } else {
        block.status = "done";
      }
      block.statusLabel = TOOL_STATUS_LABEL[block.status];
      items.push(block);
      continue;
    }
    if (block.type !== "stage") {
      items.push(block);
      continue;
    }
    const span = spanOf(block.steps);
    if (span.start != null && span.end != null && span.end > span.start) {
      block.durationSeconds = (span.end - span.start) / 1000;
      block.durationLabel = formatSeconds(block.durationSeconds);
    }
    block.stepCount = block.steps.length;
    block.stepsLabel = stepsLabel(block.stepCount);

    const error = block.steps.some((step) => step.status === "error");
    if (error) {
      block.status = "error";
    } else if (block.key.startsWith("gate:")) {
      block.status = "waiting";
    } else if (block.key.startsWith("intervention:") || block.key.startsWith("warning:")) {
      block.status = "warn";
    } else if (block.key.startsWith("recovery:")) {
      block.status = "info";
    } else if (block.key.startsWith("summary:")) {
      // The closing summary is a statement of fact, never "running".
      block.status = "info";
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

  if (completion && fold.analysis !== false) {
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
