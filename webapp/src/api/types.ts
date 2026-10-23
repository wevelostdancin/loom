/**
 * Wire types — a hand-written mirror of `loom/server/api.py` and
 * `loom/server/web_ui.py`. Keep them in sync with the pydantic models; the
 * SPA has no code generation step by design (a build-time dependency on the
 * Python package would couple the two deploys).
 */

export type SessionStatus =
  | "pending"
  | "running"
  | "waiting_hitl"
  | "done"
  | "failed"
  | "cancelled";

export type TabKey = "transcript" | "graph" | "report" | "cost";

export interface SessionSummary {
  session_id: string;
  status: SessionStatus;
  source: string | null;
  batch_id: string | null;
  task_text: string | null;
  created_at: string | null;
  updated_at: string | null;
  pending_type: string | null;
  has_report: boolean;
}

export interface SessionListResponse {
  items: SessionSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface SessionDetail {
  session: SessionSummary;
  analysis_yaml: string | null;
  pending: Pending | null;
  verdict: Verdict | null;
  cost: CostSummary | null;
  artifacts: ArtifactItem[];
  event_count: number;
  last_seq: number;
}

export interface SessionState {
  session_id: string;
  status: SessionStatus;
  updated_at: string | null;
  last_seq: number;
  event_count: number;
  pending: Pending | null;
  verdict: Verdict | null;
}

export interface Pending {
  type: string;
  content: unknown;
  created_at?: string | null;
}

export interface Verdict {
  session_id?: string;
  verdict: string;
  thresholds?: unknown;
  interventions_count?: number;
  created_at?: string | null;
}

export interface ProviderCost {
  llm_provider: string;
  input_tokens: number;
  output_tokens: number;
  calls: number;
}

export interface CostSummary {
  session_id?: string;
  by_provider: ProviderCost[];
  total_compute_seconds: number;
}

export interface ArtifactItem {
  kind: string;
  key: string;
  exists: boolean;
  size: number | null;
}

export interface SessionEvent {
  seq: number;
  kind: string;
  payload: Record<string, unknown>;
  created_at?: string | null;
}

export interface JournalPage {
  events: SessionEvent[];
  last_seq: number;
  has_more: boolean;
}

export interface BatchSummary {
  batch_id: string;
  total: number;
  created_at: string | null;
  counts: Record<string, number>;
}

export interface BatchItem {
  session_id: string;
  status: SessionStatus;
}

export interface PipelineSummary {
  name: string;
  version: string;
  description: string;
  analysis_type: string;
  input_types: string[];
  organism_scope: string[];
  reference_required: boolean;
}

export interface PipelineListResponse {
  entries: PipelineSummary[];
  errors: { path: string; error: string }[];
}

export interface AuthMe {
  authenticated: boolean;
  open_mode: boolean;
  cookie: string;
}

export interface TaskAcceptance {
  status: string;
}

/** Kinds the server publishes today (`EVENT_KINDS` in `events.py`). */
export const EVENT_KINDS = [
  "stage",
  "agent_step",
  "pipeline_progress",
  "intervention",
  "hitl_pending",
  "verdict",
  "error",
  "done",
] as const;

export type EventKind = (typeof EVENT_KINDS)[number];
