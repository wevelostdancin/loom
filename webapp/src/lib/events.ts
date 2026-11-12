/**
 * Journal folding — the client half of Loom's "presentation is derived" rule.
 *
 * The server stores raw events; the SPA turns them into the three things the
 * UI needs (graph statuses, an event log, the pending gate) with pure
 * functions. Replaying a journal page or applying one live SSE frame therefore
 * goes through exactly the same code, which is what makes a reload after a
 * reconnect produce the same screen.
 */

import type { JobStatus, Pending, SessionEvent, Verdict } from "../api/types";

export type NodeStatus = "idle" | "running" | "done" | "waiting_hitl" | "error" | "skipped";

export interface GraphNode {
  id: string;
  label: string;
  kind: "stage" | "gate" | "subprocess";
  status: NodeStatus;
  layer: number;
  detail?: string | null;
}

export interface GraphModel {
  nodes: GraphNode[];
}

/**
 * The latest PlanRun step report — the mission strip's plan progress and its
 * live phase phrase (S6a payload: {step, status, completed_steps, total_steps,
 * percent}). A Nextflow process row is a different shape and never lands here.
 */
export interface PlanChain {
  step: string | null;
  status: string | null;
  completed: number | null;
  total: number | null;
  percent: number | null;
}

export interface ProcessProgress {
  process: string;
  status: string;
  tag?: string | null;
  cpu?: number | null;
  /** Nextflow peak RSS in MB, as the trace column reports it. */
  rss?: number | null;
  /** Nextflow wall time, already human-readable ("1m 30s"), never a number. */
  elapsed?: string | null;
}

/** One background job (`bash(command, background=true)`), one row — the
 *  "один job = одна строка" pattern. The journal carries the id/command and
 *  the `job_done` record; `read_job` (JobInfo) only adds `output_tail`. */
export interface JobRow {
  id: string;
  command: string;
  status: JobStatus;
  exitCode: number | null;
}

export interface LogEntry {
  seq: number;
  kind: string;
  text: string;
  at: string | null;
  tone: "neutral" | "success" | "warn" | "error";
}

/** The `answer_delta` streaming chunk (spec §1.1): one piece of the in-flight answer. */
export interface AnswerDelta {
  text_delta: string;
}

/** One step of the compiled plan (`plan_compiled`), with its live status. */
export interface PlanStepRow {
  id: string;
  pipeline: string;
  kind: string;
  needs: string[];
  status: NodeStatus;
}

export interface FoldResult {
  graph: GraphModel;
  log: LogEntry[];
  pending: Pending | null;
  verdict: Verdict | null;
  error: string | null;
  processes: ProcessProgress[];
  /** Background jobs known to the journal, in first-seen order. */
  jobs: JobRow[];
  finished: boolean;
  /**
   * Whether the session performed an analysis (a plan/run exists). `null`
   * while the journal has no terminal event; `false` means the session was a
   * conversation and has no report.
   */
  analysis: boolean | null;
  /**
   * Percent of the planned chain finished so far (S6a), or `null` when the
   * journal carries no percent. The chain strip turns determinate only with a
   * real number: an invented 0% would claim knowledge the journal lacks.
   */
  progress: number | null;
  /** Latest plan step report; `null` until the plan reports at least once. */
  chain: PlanChain | null;
  /**
   * The compiled plan, in execution order. `null` before `plan_compiled`:
   * the inspector draws the macro structure only when the server published
   * one, never a guessed chain.
   */
  plan: PlanStepRow[] | null;
  /**
   * The in-flight answer being streamed (`answer_delta`), or `null` when
   * nothing is being said. Ephemeral by design: the settled message replaces
   * it, and a stream that died leaves no draft behind — what was never
   * delivered is never drawn as a result.
   */
  answerDraft: string | null;
}

/**
 * Static topology: `[id, label, kind, layer]` in execution order.
 *
 * A manifest carries no design gates: the plan, its parameters and its
 * conclusion are not approved by a human, so the graph has no nodes for them.
 * What is left is the run itself and the two pauses that remain — the QC
 * preflight and a run that needs a person.
 */
const TOPOLOGY: ReadonlyArray<readonly [string, string, GraphNode["kind"], number]> = [
  ["select_pipeline", "Выбор пайплайна", "stage", 0],
  ["plan", "План", "stage", 1],
  ["prepare_params", "Параметры", "stage", 2],
  ["qc_gate", "QC-контроль", "gate", 3],
  ["run_pipeline", "Запуск пайплайна", "stage", 4],
  ["manual_review", "Ручная проверка", "gate", 5],
  ["generate", "Генерация", "stage", 6],
  ["execute", "Выполнение кода", "stage", 7],
  ["interpret", "Интерпретация", "stage", 8],
];

/**
 * HITL gate type → graph node id.
 *
 * The four primitives: a question and an effect approval interrupt an agent
 * step, run recovery (an open run, a lost exit code, a failed repair) and the
 * QC preflight park the run itself. Unknown types fall back to `manual_review`.
 */
export const GATE_NODES: Record<string, string> = {
  qc_gate: "qc_gate",
  manual_review: "manual_review",
  interrupted_run: "manual_review",
  verified_without_exit_code: "manual_review",
};

/** Nextflow process status → node status (the trace file uses these words). */
const PROCESS_STATUS: Record<string, NodeStatus> = {
  running: "running",
  submitted: "running",
  completed: "done",
  done: "done",
  cached: "done",
  failed: "error",
  error: "error",
  aborted: "error",
};

const TERMINAL: ReadonlySet<NodeStatus> = new Set(["done", "error", "skipped"]);

/** PlanRun step status (the `pipeline_progress` contract) -> node status. */
const STEP_STATUS: Record<string, NodeStatus> = {
  ok: "done",
  planned: "idle",
  running: "running",
  failed: "error",
  skipped: "skipped",
  cancelled: "error",
  interrupted: "error",
};

function emptyGraph(): GraphModel {
  return {
    nodes: TOPOLOGY.map(([id, label, kind, layer]) => ({
      id,
      label,
      kind,
      status: "idle" as NodeStatus,
      layer,
    })),
  };
}

function str(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** One clipped line of prose for the event log. */
function firstLine(value: unknown, limit = 80): string {
  const text = (str(value) ?? "").replace(/\s+/g, " ").trim();
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

function argument(payload: Record<string, unknown>, key: string): string | null {
  const args = payload.arguments;
  if (!args || typeof args !== "object") return null;
  return str((args as Record<string, unknown>)[key]);
}

function argumentFlag(payload: Record<string, unknown>, key: string): boolean {
  const args = payload.arguments;
  if (!args || typeof args !== "object") return false;
  return (args as Record<string, unknown>)[key] === true;
}

/** The job a journal record talks about: an explicit id, or the one the tool
 *  result announced («job <id> started in the background», «background job
 *  <id>», or a `job_id` echo). */
function jobIdOf(payload: Record<string, unknown>): string | null {
  const direct = str(payload.job_id) ?? argument(payload, "job_id");
  if (direct) return direct;
  const text = `${str(payload.observation) ?? ""} ${str(payload.summary) ?? ""}`;
  return (
    /job_id["']?\s*[:=]\s*"?([A-Za-z0-9_-]+)/.exec(text)?.[1] ??
    /\bjob ([A-Za-z0-9_-]{6,}) started/.exec(text)?.[1] ??
    /\bbackground job ([A-Za-z0-9_-]+)/.exec(text)?.[1] ??
    null
  );
}

function logText(event: SessionEvent): string {
  const payload = event.payload ?? {};
  switch (event.kind) {
    case "stage":
      return `этап · ${str(payload.node) ?? "?"}`;
    case "agent_step":
      if (str(payload.tool)) return `инструмент · ${str(payload.tool)}`;
      if (str(payload.action) === "final") return "финальный ответ";
      return `шаг агента · ${str(payload.node) ?? "?"}${str(payload.mode) ? ` (${str(payload.mode)})` : ""}`;
    case "pipeline_progress": {
      // Two shapes share this kind: a PlanRun step carries the pinned
      // {step, status, completed_steps, total_steps, percent} contract, an old
      // replay carries a Nextflow process row (process/tag/percent_cpu).
      const label = str(payload.process) ?? str(payload.step) ?? "процесс";
      const percent = num(payload.percent);
      const completed = num(payload.completed_steps);
      const total = num(payload.total_steps);
      const count = completed !== null && total !== null ? ` · ${completed}/${total}` : "";
      return `${label} · ${str(payload.status) ?? "?"}${
        str(payload.tag) ? ` [${str(payload.tag)}]` : ""
      }${count}${percent !== null ? ` · ${percent}%` : ""}`;
    }
    case "plan_compiled": {
      const count = Array.isArray(payload.steps) ? payload.steps.length : 0;
      return `план собран · ${count} ${count === 1 ? "шаг" : "шагов"}`;
    }
    case "intervention":
      return `интервенция · ${str(payload.strategy) ?? str(payload.reason) ?? "самолечение"}`;
    case "hitl_pending":
      return `ожидает подтверждения · ${str(payload.type) ?? "?"}`;
    case "hitl_resolved":
      return `решение принято · ${str(payload.decision) ?? "?"}`;
    case "profile_report":
      return "профиль данных готов";
    case "corpus_summary":
      return `итог сессии · ${str(payload.text) ?? "сводка вложений недоступна"}`;
    case "verdict":
      return `вердикт · ${str(payload.verdict) ?? "?"}`;
    case "error":
      return `ошибка · ${str(payload.error) ?? str(payload.exit_code) ?? "?"}`;
    case "warning":
      return `предупреждение · ${str(payload.code) ?? str(payload.message) ?? "?"}`;
    case "done":
      return `завершено · ${str(payload.status) ?? "done"}`;
    case "recovery_started":
      return `восстановление · ${str(payload.runtime) ?? "сессия"}`;
    case "recovery_adopted":
      return "прогоны прошлого запуска приняты";
    case "recovery_resumed":
      return "восстановление продолжено";
    case "recovery_hitl":
      return `восстановление остановлено · ${str(payload.reason) ?? "?"}`;
    case "assistant": {
      const text = firstLine(payload.text);
      return text ? `ассистент · ${text}` : "ассистент";
    }
    case "user_message": {
      const text = firstLine(payload.text);
      return text ? `оператор · ${text}` : "сообщение оператора";
    }
    case "tool_started":
      return `инструмент · ${str(payload.tool) ?? "запуск"}`;
    default:
      return event.kind;
  }
}

function logTone(kind: string, payload: Record<string, unknown>): LogEntry["tone"] {
  if (kind === "error") return "error";
  if (kind === "intervention") return "warn";
  // A warning is neither a success nor a failure: it is a fact worth reading.
  if (kind === "warning" || kind === "recovery_started" || kind === "recovery_hitl") return "warn";
  if (kind === "verdict" || kind === "done") return "success";
  if (kind === "hitl_resolved") {
    // A refusal is a decision, not a success: only an approval (or a resume)
    // is a green row; reject/rewind/cancel keep their warning colour.
    const decision = str(payload.decision);
    return decision === "reject" || decision === "rewind" || decision === "cancel"
      ? "warn"
      : "success";
  }
  if (kind === "pipeline_progress") {
    const status = str(payload.status);
    if (status === "failed" || status === "error") return "error";
    if (status === "completed" || status === "done" || status === "ok") return "success";
  }
  return "neutral";
}

/**
 * Whether this frame ends the in-flight answer being streamed by `answer_delta`.
 *
 * A turn may speak before it acts: the model publishes commentary, then runs
 * tools, then answers. Only the final answer (or the end of the turn) settles
 * the draft — a tool call starting must not wipe the words already on screen.
 */
export function settlesDraft(event: SessionEvent): boolean {
  if (event.kind === "assistant" || event.kind === "done" || event.kind === "error") return true;
  return event.kind === "agent_step" && str((event.payload ?? {}).action) === "final";
}

/** Mutable fold state: replay and live frames run the same `foldStep` over it. */
interface FoldState {
  graph: GraphModel;
  byId: Map<string, GraphNode>;
  processes: Map<string, ProcessProgress>;
  jobs: Map<string, JobRow>;
  log: LogEntry[];
  current: string | null;
  eventPending: Pending | null;
  verdict: Verdict | null;
  error: string | null;
  finished: boolean;
  analysis: boolean | null;
  // Old journals predate the done.analysis flag: infer an analysis from the
  // events that only a pipeline run emits.
  sawAnalysis: boolean;
  progress: number | null;
  chain: PlanChain | null;
  plan: PlanStepRow[] | null;
  answerDraft: string | null;
}

/** Folded log window; the result never needs a longer one. */
const MAX_FOLD_LOG = 500;

function emptyFoldState(): FoldState {
  const graph = emptyGraph();
  return {
    graph,
    byId: new Map(graph.nodes.map((node) => [node.id, node])),
    processes: new Map(),
    jobs: new Map(),
    log: [],
    current: null,
    eventPending: null,
    verdict: null,
    error: null,
    finished: false,
    analysis: null,
    sawAnalysis: false,
    progress: null,
    chain: null,
    plan: null,
    answerDraft: null,
  };
}

function mark(state: FoldState, id: string, status: NodeStatus, detail?: string | null): void {
  const node = state.byId.get(id);
  if (!node) return;
  node.status = status;
  if (detail !== undefined) node.detail = detail;
}

/**
 * Apply one journal event to the accumulator.
 *
 * This is the only fold implementation: a replay feeds a whole journal, a live
 * connection feeds one read's worth of frames, and both produce the same view.
 */
function foldStep(state: FoldState, event: SessionEvent): void {
  const payload = event.payload ?? {};
  if (event.kind === "answer_delta") {
    // Streaming chunks live only in the draft; the log records what settled.
    const delta: AnswerDelta = {
      text_delta: str(payload.text_delta) ?? "",
    };
    state.answerDraft = (state.answerDraft ?? "") + delta.text_delta;
    return;
  }
  // The draft survives the rest of its turn — commentary and tool frames
  // arrive while the model is still writing; only a settled answer ends it.
  if (settlesDraft(event)) state.answerDraft = null;
  // Background jobs (Task 6): bash(background=true) is the one thing that
  // opens a row; a `job_done` record closes it. A closed stream keeps the
  // last known state until the next replay — the jobs are process-local.
  const closing = str(payload.action) === "job_done" || event.kind === "job_done";
  const jobId = jobIdOf(payload);
  const launch = str(payload.tool) === "bash" && argumentFlag(payload, "background");
  if (jobId && (launch || closing)) {
    const row = state.jobs.get(jobId) ?? {
      id: jobId,
      command: str(payload.command) ?? argument(payload, "command") ?? "",
      status: "running" as JobStatus,
      exitCode: null,
    };
    if (closing) {
      const code = num(payload.exit_code);
      row.exitCode = code;
      row.status =
        code !== null && code !== 0
          ? "failed"
          : str(payload.outcome) === "error"
            ? "failed"
            : "done";
    }
    state.jobs.set(jobId, row);
  }
  if (
    event.kind === "stage" ||
    event.kind === "pipeline_progress" ||
    event.kind === "verdict" ||
    event.kind === "intervention" ||
    (event.kind === "agent_step" && ["run_plan", "read_run"].includes(str(payload.tool) ?? ""))
  ) {
    state.sawAnalysis = true;
  }
  switch (event.kind) {
    case "stage":
    case "agent_step": {
      const node = str(payload.node);
      if (!node) break;
      if (state.current && state.current !== node) {
        const previous = state.byId.get(state.current);
        if (previous && previous.status === "running") previous.status = "done";
      }
      mark(state, node, "done");
      state.current = node;
      if (!state.finished) mark(state, node, "running");
      break;
    }
    case "hitl_pending": {
      const gate = GATE_NODES[str(payload.type) ?? ""] ?? "manual_review";
      const interaction = str(payload.interaction_type);
      state.eventPending = {
        type: str(payload.type) ?? "manual_review",
        interaction_type:
          interaction === "choice" || interaction === "correction" || interaction === "approval"
            ? interaction
            : undefined,
        content: payload.content ?? null,
        created_at: event.created_at ?? null,
      };
      mark(state, gate, "waiting_hitl");
      state.current = gate;
      break;
    }
    case "hitl_resolved": {
      // The gate is gone: a later frame without a new hitl_pending is proof
      // it was answered, and the graph must stop claiming a human is needed.
      state.eventPending = null;
      for (const node of state.graph.nodes) {
        if (node.status === "waiting_hitl") node.status = "done";
      }
      break;
    }
    case "plan_compiled": {
      const steps = Array.isArray(payload.steps) ? payload.steps : [];
      state.plan = steps
        .filter(
          (item): item is Record<string, unknown> => Boolean(item) && typeof item === "object",
        )
        .map((item) => ({
          id: str(item.id) ?? "?",
          pipeline: str(item.pipeline) ?? "",
          kind: str(item.kind) ?? "pipeline",
          needs: Array.isArray(item.needs) ? item.needs.map((need) => String(need)) : [],
          status: "idle" as NodeStatus,
        }));
      break;
    }
    case "pipeline_progress": {
      // S6a: a chain step reports the percent of the chain finished so far;
      // a Nextflow trace row reports one process instead. Both are the same
      // event kind, so the percent is read before the process check.
      const percent = num(payload.percent);
      const clamped = percent !== null ? Math.max(0, Math.min(100, Math.round(percent))) : null;
      if (clamped !== null) state.progress = clamped;
      // A PlanRun step report names the step: it moves the macro row.
      const stepId = str(payload.step);
      if (state.plan && stepId) {
        const row = state.plan.find((item) => item.id === stepId);
        const status = STEP_STATUS[str(payload.status) ?? ""];
        if (row && status) row.status = status;
      }
      const name = str(payload.process);
      if (!name) {
        // The PlanRun shape: remember it for the mission strip's phase
        // phrase («сборка · шаг 2/4») and plan bar.
        state.chain = {
          step: str(payload.step),
          status: str(payload.status),
          completed: num(payload.completed_steps),
          total: num(payload.total_steps),
          percent: clamped,
        };
        break;
      }
      const status = str(payload.status) ?? "running";
      state.processes.set(name, {
        process: name,
        status,
        tag: str(payload.tag),
        cpu: num(payload.percent_cpu),
        rss: num(payload.peak_rss),
        elapsed: str(payload.elapsed),
      });
      const nodeStatus = PROCESS_STATUS[status] ?? "running";
      if (!state.byId.has(name)) {
        const node: GraphNode = {
          id: name,
          label: name,
          kind: "subprocess",
          status: nodeStatus,
          layer: 6.5,
          detail: str(payload.tag),
        };
        state.graph.nodes.push(node);
        state.byId.set(name, node);
      } else {
        mark(state, name, nodeStatus, str(payload.tag));
      }
      break;
    }
    case "intervention":
      break;
    case "verdict": {
      state.verdict = {
        verdict: str(payload.verdict) ?? "unknown",
        interventions_count: num(payload.interventions_count) ?? undefined,
        created_at: event.created_at ?? null,
      };
      for (const node of state.graph.nodes) {
        if (node.status === "running") node.status = "done";
      }
      break;
    }
    case "error": {
      state.error = str(payload.error) ?? `exit code ${str(payload.exit_code) ?? "?"}`;
      if (state.current) mark(state, state.current, "error", state.error);
      break;
    }
    case "done": {
      state.finished = true;
      state.analysis = typeof payload.analysis === "boolean" ? payload.analysis : state.sawAnalysis;
      for (const node of state.graph.nodes) {
        if (node.status !== "idle" && node.status !== "error") node.status = "done";
      }
      break;
    }
    default:
      break;
  }
  if (event.kind !== "done") {
    state.log.push({
      seq: event.seq,
      kind: event.kind,
      text: logText(event),
      at: event.created_at ?? null,
      tone: logTone(event.kind, payload),
    });
  }
}

function renderFold(state: FoldState, pending: Pending | null | undefined): FoldResult {
  // The server snapshot is authoritative: when it says "no gate", a gate
  // event that predates the snapshot (or was resolved by a path that published
  // no hitl_resolved) must not keep the graph in "waiting for a human".
  if (pending === null) {
    for (const node of state.graph.nodes) {
      if (node.status === "waiting_hitl") node.status = "done";
    }
  }

  return {
    graph: { nodes: state.graph.nodes.map((node) => ({ ...node })) },
    log: state.log.slice(-MAX_FOLD_LOG),
    pending: pending !== undefined ? pending : state.eventPending,
    verdict: state.verdict,
    error: state.error,
    processes: [...state.processes.values()],
    jobs: [...state.jobs.values()].map((row) => ({ ...row })),
    finished: state.finished,
    analysis: state.analysis ?? state.sawAnalysis,
    progress: state.progress,
    chain: state.chain,
    plan: state.plan ? state.plan.map((row) => ({ ...row })) : null,
    answerDraft: state.answerDraft,
  };
}

/**
 * Resolve the server snapshot against the journal it describes.
 *
 * A snapshot fetched before the journal (its `last_seq` is older than the
 * newest event) cannot demote a gate the journal already shows: opening a
 * session fetches the detail first and the pages after it, so the gate event
 * legitimately lands after the snapshot. Only a snapshot at least as new as the
 * journal is authoritative about the gate.
 */
function snapshotPending(
  events: readonly SessionEvent[],
  pending: Pending | null | undefined,
  snapshotSeq: number | undefined,
): Pending | null | undefined {
  if (pending === undefined || snapshotSeq === undefined) return pending;
  const last = events.at(-1)?.seq ?? 0;
  return last > snapshotSeq ? undefined : pending;
}

function applyEvents(state: FoldState, events: readonly SessionEvent[]): void {
  for (const event of events) foldStep(state, event);
  // The live stream is unbounded: keep the accumulator's log window bounded
  // (the result is capped at 500 anyway).
  if (state.log.length > MAX_FOLD_LOG * 2) state.log = state.log.slice(-MAX_FOLD_LOG);
}

/**
 * Fold events into UI state.
 *
 * Rules: a stage that emitted
 * an event is `done`, the last one seen is `running`, a pending gate is
 * `waiting_hitl`, an error marks the current node, and a terminal verdict/done
 * closes every node that was reached.
 *
 * @param events Journal events in ascending `seq`.
 * @param pending Authoritative pending gate from the server (`/sessions/{id}` or
 *   `/state`). When supplied — even as ``null`` — it wins over the last
 *   `hitl_pending` event, which may already be resolved; omit it when no
 *   server snapshot is at hand and derive the gate from the journal.
 * @param snapshotSeq `last_seq` of the snapshot that produced `pending`. When
 *   the journal is newer than the snapshot, the journal owns the gate (the
 *   snapshot predates the gate event and must not demote it).
 */
export function foldEvents(
  events: readonly SessionEvent[],
  pending?: Pending | null,
  snapshotSeq?: number,
): FoldResult {
  return foldJournal(events, pending, snapshotSeq).fold;
}

/**
 * A fold that accepts live frames without replaying the journal.
 *
 * `fold` is the current view; `append` applies events that come after the last
 * one folded and returns the new view. The accumulator keeps the graph, the
 * job/process maps and the counters across batches, so a live frame costs the
 * frame instead of a full re-fold of the window.
 */
export interface LiveFold {
  /** Current folded view; replaced by every `append`. */
  fold: FoldResult;
  append(events: readonly SessionEvent[], pending?: Pending | null): FoldResult;
}

/**
 * Build a fold for `events` and return it with an `append` for live frames.
 *
 * @param events Journal events in ascending `seq`.
 * @param pending Server snapshot gate (see `foldEvents`).
 * @param snapshotSeq `last_seq` of the snapshot that produced `pending`.
 */
export function foldJournal(
  events: readonly SessionEvent[],
  pending?: Pending | null,
  snapshotSeq?: number,
): LiveFold {
  const state = emptyFoldState();
  applyEvents(state, events);
  const live: LiveFold = {
    fold: renderFold(state, snapshotPending(events, pending, snapshotSeq)),
    append(incoming, nextPending) {
      applyEvents(state, incoming);
      live.fold = renderFold(state, nextPending);
      return live.fold;
    },
  };
  return live;
}

/**
 * Merge live frames into an existing fold without replaying the whole journal.
 *
 * A fold is cheap (a few hundred events), so this simply re-folds the full
 * list; keeping one code path is deliberate — divergent incremental rules are
 * how a UI and a replay start disagreeing.
 */
export function appendEvents(
  events: readonly SessionEvent[],
  incoming: readonly SessionEvent[],
  pending?: Pending | null,
): FoldResult {
  return foldEvents([...events, ...incoming], pending);
}

/** The stage the run is on right now: a gate awaiting a human, else the live stage. */
export function activeNode(graph: GraphModel): GraphNode | null {
  const waiting = graph.nodes.find((node) => node.status === "waiting_hitl");
  if (waiting) return waiting;
  return (
    [...graph.nodes]
      .reverse()
      .find((node) => node.status === "running" && node.kind !== "subprocess") ?? null
  );
}

export { TERMINAL };
