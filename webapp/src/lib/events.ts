/**
 * Journal folding — the client half of Loom's "presentation is derived" rule.
 *
 * The server stores raw events; the SPA turns them into the three things the
 * UI needs (graph statuses, an event log, the pending gate) with pure
 * functions. Replaying a journal page or applying one live SSE frame therefore
 * goes through exactly the same code, which is what makes a reload after a
 * reconnect produce the same screen.
 */

import type { Pending, SessionEvent, Verdict } from "../api/types";

export type NodeStatus = "idle" | "running" | "done" | "waiting_hitl" | "error" | "skipped";

export interface GraphNode {
  id: string;
  label: string;
  kind: "stage" | "gate" | "subprocess";
  status: NodeStatus;
  layer: number;
  detail?: string | null;
}

export interface GraphEdge {
  source: string;
  target: string;
  kind: "forward" | "reject";
}

export interface GraphModel {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface ProcessProgress {
  process: string;
  status: string;
  tag?: string | null;
  cpu?: number | null;
  rss?: number | null;
  elapsed?: number | null;
}

export interface LogEntry {
  seq: number;
  kind: string;
  text: string;
  at: string | null;
  tone: "neutral" | "success" | "warn" | "error";
}

export interface FoldResult {
  graph: GraphModel;
  log: LogEntry[];
  pending: Pending | null;
  verdict: Verdict | null;
  error: string | null;
  processes: ProcessProgress[];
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
}

/** Static topology: `[id, label, kind, layer]` in execution order. */
const TOPOLOGY: ReadonlyArray<readonly [string, string, GraphNode["kind"], number]> = [
  ["select_pipeline", "Выбор пайплайна", "stage", 0],
  ["approve_pipeline_choice", "Утверждение выбора", "gate", 1],
  ["plan", "План", "stage", 2],
  ["approve_plan", "Утверждение плана", "gate", 3],
  ["prepare_params", "Параметры", "stage", 4],
  ["approve_params", "Утверждение параметров", "gate", 5],
  ["run_pipeline", "Запуск пайплайна", "stage", 6],
  ["manual_review", "Ручная проверка", "gate", 7],
  ["generate", "Генерация", "stage", 8],
  ["execute", "Выполнение кода", "stage", 9],
  ["interpret", "Интерпретация", "stage", 10],
  ["approve_conclusion", "Утверждение вывода", "gate", 11],
];

const STATIC_EDGES: ReadonlyArray<readonly [string, string, GraphEdge["kind"]]> = [
  ["select_pipeline", "approve_pipeline_choice", "forward"],
  ["approve_pipeline_choice", "plan", "forward"],
  ["approve_pipeline_choice", "select_pipeline", "reject"],
  ["plan", "approve_plan", "forward"],
  ["approve_plan", "prepare_params", "forward"],
  ["approve_plan", "plan", "reject"],
  ["prepare_params", "approve_params", "forward"],
  ["approve_params", "run_pipeline", "forward"],
  ["approve_params", "prepare_params", "reject"],
  ["run_pipeline", "generate", "forward"],
  ["run_pipeline", "manual_review", "forward"],
  ["manual_review", "generate", "forward"],
  ["generate", "execute", "forward"],
  ["generate", "interpret", "forward"],
  ["execute", "generate", "reject"],
  ["interpret", "approve_conclusion", "forward"],
  ["approve_conclusion", "interpret", "reject"],
];

/** HITL gate type → graph node id. Unknown types fall back to `manual_review`. */
export const GATE_NODES: Record<string, string> = {
  pipeline_choice: "approve_pipeline_choice",
  plan: "approve_plan",
  params: "approve_params",
  conclusion: "approve_conclusion",
  manual_review: "manual_review",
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

export const NODE_STATUS_LABEL: Record<NodeStatus, string> = {
  idle: "ожидание",
  running: "выполняется",
  done: "готово",
  waiting_hitl: "ожидает подтверждения",
  error: "ошибка",
  skipped: "пропущено",
};

const TERMINAL: ReadonlySet<NodeStatus> = new Set(["done", "error", "skipped"]);

function emptyGraph(): GraphModel {
  return {
    nodes: TOPOLOGY.map(([id, label, kind, layer]) => ({
      id,
      label,
      kind,
      status: "idle" as NodeStatus,
      layer,
    })),
    edges: STATIC_EDGES.map(([source, target, kind]) => ({ source, target, kind })),
  };
}

/**
 * Edges the fold does not declare but execution actually took.
 *
 * The agent-only path skips registered stages without emitting gate events, so
 * static edges leave consecutive reached stages disconnected. Link them in
 * layer order; callers render these as dotted "bypass" arrows.
 */
export function shortcutEdges(graph: GraphModel): GraphEdge[] {
  const declared = new Set(graph.edges.map((edge) => `${edge.source}->${edge.target}`));
  const reached = graph.nodes
    .filter((node) => node.status !== "idle" && node.kind !== "subprocess")
    .sort((left, right) => left.layer - right.layer);
  const reachedIds = new Set(reached.map((node) => node.id));
  const leavesToReached = (id: string) =>
    graph.edges.some((edge) => edge.source === id && reachedIds.has(edge.target));
  const entersFromReached = (id: string) =>
    graph.edges.some((edge) => edge.target === id && reachedIds.has(edge.source));
  const derived: GraphEdge[] = [];
  reached.forEach((node, index) => {
    const next = reached[index + 1];
    if (!next || next.layer <= node.layer) return;
    // A declared continuation of either endpoint already explains the path;
    // only genuinely undeclared hops become bypass edges.
    if (declared.has(`${node.id}->${next.id}`)) return;
    if (leavesToReached(node.id) || entersFromReached(next.id)) return;
    derived.push({ source: node.id, target: next.id, kind: "forward" });
  });
  return derived;
}

function str(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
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
    case "intervention":
      return `интервенция · ${str(payload.strategy) ?? str(payload.reason) ?? "самолечение"}`;
    case "hitl_pending":
      return `ожидает подтверждения · ${str(payload.type) ?? "?"}`;
    case "profile_report":
      return "профиль данных готов";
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
    case "assistant":
      return "ассистент";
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
  if (kind === "pipeline_progress") {
    const status = str(payload.status);
    if (status === "failed" || status === "error") return "error";
    if (status === "completed" || status === "done" || status === "ok") return "success";
  }
  return "neutral";
}

/**
 * Fold events into UI state.
 *
 * Rules mirror `web/ui/graph_model.py` (the Gradio view): a stage that emitted
 * an event is `done`, the last one seen is `running`, a pending gate is
 * `waiting_hitl`, an error marks the current node, and a terminal verdict/done
 * closes every node that was reached.
 *
 * @param events Journal events in ascending `seq`.
 * @param pending Authoritative pending gate from the server (`/sessions/{id}` or
 *   `/state`). When supplied — even as ``null`` — it wins over the last
 *   `hitl_pending` event, which may already be resolved; omit it when no
 *   server snapshot is at hand and derive the gate from the journal.
 */
export function foldEvents(events: readonly SessionEvent[], pending?: Pending | null): FoldResult {
  const graph = emptyGraph();
  const byId = new Map(graph.nodes.map((node) => [node.id, node]));
  const processes = new Map<string, ProcessProgress>();
  const log: LogEntry[] = [];
  let current: string | null = null;
  let eventPending: Pending | null = null;
  let verdict: Verdict | null = null;
  let error: string | null = null;
  let finished = false;
  let analysis: boolean | null = null;
  // Old journals predate the done.analysis flag: infer an analysis from the
  // events that only a pipeline run emits.
  let sawAnalysis = false;
  let progress: number | null = null;

  const mark = (id: string, status: NodeStatus, detail?: string | null) => {
    const node = byId.get(id);
    if (!node) return;
    node.status = status;
    if (detail !== undefined) node.detail = detail;
  };

  for (const event of events) {
    const payload = event.payload ?? {};
    if (
      event.kind === "stage" ||
      event.kind === "pipeline_progress" ||
      event.kind === "verdict" ||
      event.kind === "intervention" ||
      (event.kind === "agent_step" && ["run_plan", "read_run"].includes(str(payload.tool) ?? ""))
    ) {
      sawAnalysis = true;
    }
    switch (event.kind) {
      case "stage":
      case "agent_step": {
        const node = str(payload.node);
        if (!node) break;
        if (current && current !== node) {
          const previous = byId.get(current);
          if (previous && previous.status === "running") previous.status = "done";
        }
        mark(node, "done");
        current = node;
        if (!finished) mark(node, "running");
        break;
      }
      case "hitl_pending": {
        const gate = GATE_NODES[str(payload.type) ?? ""] ?? "manual_review";
        const interaction = str(payload.interaction_type);
        eventPending = {
          type: str(payload.type) ?? "manual_review",
          interaction_type:
            interaction === "choice" || interaction === "correction" || interaction === "approval"
              ? interaction
              : undefined,
          content: payload.content ?? null,
          created_at: event.created_at ?? null,
        };
        mark(gate, "waiting_hitl");
        current = gate;
        break;
      }
      case "pipeline_progress": {
        // S6a: a chain step reports the percent of the chain finished so far;
        // a Nextflow trace row reports one process instead. Both are the same
        // event kind, so the percent is read before the process check.
        const percent = num(payload.percent);
        if (percent !== null) progress = Math.max(0, Math.min(100, Math.round(percent)));
        const name = str(payload.process);
        if (!name) break;
        const status = str(payload.status) ?? "running";
        processes.set(name, {
          process: name,
          status,
          tag: str(payload.tag),
          cpu: num(payload.percent_cpu),
          rss: num(payload.peak_rss),
          elapsed: num(payload.elapsed),
        });
        const nodeStatus = PROCESS_STATUS[status] ?? "running";
        if (!byId.has(name)) {
          const node: GraphNode = {
            id: name,
            label: name,
            kind: "subprocess",
            status: nodeStatus,
            layer: 6.5,
            detail: str(payload.tag),
          };
          graph.nodes.push(node);
          byId.set(name, node);
          graph.edges.push({ source: "run_pipeline", target: name, kind: "forward" });
        } else {
          mark(name, nodeStatus, str(payload.tag));
        }
        break;
      }
      case "intervention":
        break;
      case "verdict": {
        verdict = {
          verdict: str(payload.verdict) ?? "unknown",
          interventions_count: num(payload.interventions_count) ?? undefined,
          created_at: event.created_at ?? null,
        };
        for (const node of graph.nodes) {
          if (node.status === "running") node.status = "done";
        }
        break;
      }
      case "error": {
        error = str(payload.error) ?? `exit code ${str(payload.exit_code) ?? "?"}`;
        if (current) mark(current, "error", error);
        break;
      }
      case "done": {
        finished = true;
        analysis = typeof payload.analysis === "boolean" ? payload.analysis : sawAnalysis;
        for (const node of graph.nodes) {
          if (node.status !== "idle" && node.status !== "error") node.status = "done";
        }
        break;
      }
      default:
        break;
    }
    if (event.kind !== "done") {
      log.push({
        seq: event.seq,
        kind: event.kind,
        text: logText(event),
        at: event.created_at ?? null,
        tone: logTone(event.kind, payload),
      });
    }
  }

  return {
    graph,
    log: log.slice(-500),
    pending: pending !== undefined ? pending : eventPending,
    verdict,
    error,
    processes: [...processes.values()],
    finished,
    analysis: analysis ?? sawAnalysis,
    progress,
  };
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

/** Whether a node should show its "detail" line (currently only processes). */
export function nodeDetail(node: GraphNode): string | null {
  if (node.kind === "subprocess") return node.detail ?? null;
  return null;
}

export { TERMINAL };
