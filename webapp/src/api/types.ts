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
  // Operator pause (spec §1.2): stopped at a step boundary, resumable.
  | "paused"
  | "done"
  | "failed"
  | "refused"
  | "cancelled";

/**
 * Session views. An Auto session has the first three; an Explore session adds
 * the research panes (spec §4.2) and the research report behind "report".
 */
export type TabKey =
  | "transcript"
  | "report"
  | "cost"
  | "corpus"
  | "hypotheses"
  | "artifacts"
  | "journal";

/** Pilot trust contract: reproduce is authoritative, explore is not. */
export type RunMode = "reproduce" | "explore";

/**
 * How the agent runs a session (spec §3.2): auto, or the Explore ecosystem.
 *
 * "manual" is no longer a mode: the HITL toggle of Auto carries it as
 * `HitlProfile`. Legacy rows may still report it, so `agentModeOf` maps it
 * to auto.
 */
export type AgentMode = "auto" | "explore";

/**
 * How often the agent stops for a human (spec §3.2): `smart` works alone and
 * asks only when genuinely blocked, `manual` stops after every step.
 */
export type HitlProfile = "smart" | "manual";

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
  mode: RunMode | null;
  agent_mode: AgentMode | null;
  /** HITL toggle of the run (spec §3.2); absent on older servers. */
  hitl_profile?: HitlProfile | null;
  actor: string | null;
  pipeline_name: string | null;
  data_dir: string | null;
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

/** `PATCH /sessions/{id}/hitl`: the profile that applies from the next step. */
export interface HitlResult {
  agent_mode: AgentMode;
  hitl_profile: HitlProfile;
}

// -- research corpus and topics (spec §4.1, §8.1) -------------------------

/** Kinds the corpus stores (`ENTITY_MODELS` in `loom/corpus/models.py`). */
export type CorpusKind =
  | "paper"
  | "claim"
  | "dataset"
  | "method"
  | "algorithm"
  | "hypothesis"
  | "experiment_note";

/** One corpus row: a typed payload plus where it came from. */
export interface CorpusEntity {
  id: string;
  /** Open for new kinds; the known ones are `CorpusKind`. */
  kind: CorpusKind | (string & {});
  topic_id: string | null;
  session_id: string | null;
  created_at: string;
  payload: Record<string, unknown>;
}

/** Accumulated corpus of a topic by kind (`GET /corpus/topics` counters). */
export interface TopicCounts {
  papers: number;
  claims: number;
  algorithms: number;
  hypotheses: number;
}

/** One research topic: the shell around a series of sessions. */
export interface TopicView {
  id: string;
  title: string;
  question: string;
  created_at: string;
}

/** A topic as the Explore home lists it, with its counters nested. */
export interface TopicSummary extends TopicView {
  counts: TopicCounts;
}

export interface TopicListResponse {
  topics: TopicSummary[];
}

export interface TopicCreateInput {
  title: string;
  question?: string;
}

/** `GET /corpus/topics/{id}/entities`: the corpus of one topic. */
export interface TopicEntitiesResponse {
  topic_id: string;
  entities: CorpusEntity[];
}

/**
 * `GET /sessions/{id}/corpus`: the corpus a session wrote, for a session that
 * has no topic yet. The shape mirrors the topic response with the session id.
 */
export interface SessionEntitiesResponse {
  session_id: string;
  entities: CorpusEntity[];
}

/** One promotion proposal waiting for a human decision (corpus §11). */
export interface PromotionView {
  proposal_id: string;
  algorithm_id: string;
  session_id: string | null;
  target: string;
  status: string;
  name: string;
  target_path: string;
  created_at: string;
  approved_at: string | null;
  approved_by: string | null;
  payload: Record<string, unknown>;
}

/** `GET /corpus/promotions`: the approval queue of one session. */
export interface PromotionListResponse {
  items: PromotionView[];
}

/** `POST /sessions/{id}/topic`: the session→topic link that was stored. */
export interface SessionTopicView {
  session_id: string;
  topic_id: string;
}

/** `GET /sessions/{id}/facts`: the durable session facts the UI reads. */
export interface SessionFactsResponse {
  session_id: string;
  facts: Record<string, unknown>;
}

/** Provider override saved from the settings dialog (GET/PUT /settings/llm). */
export interface LlmSettingsView {
  source: string;
  model: string;
  base_url: string;
  /** Whether a key is configured; the key itself never leaves the server. */
  api_key_set: boolean;
  api_key_hint: string;
  providers: string[];
}

export interface LlmSettingsInput {
  source?: string;
  model?: string;
  base_url?: string;
  /** Omitted or empty keeps the stored key. */
  api_key?: string;
}

/** What a human is asked to do at a HITL stop (docs/pilot.md D10). */
export type InteractionType = "approval" | "choice" | "correction";

export interface Pending {
  type: string;
  /** Kind of interaction; older sessions may not carry it (defaults to approval). */
  interaction_type?: InteractionType;
  content: unknown;
  created_at?: string | null;
}

/** One calibration metric against its threshold (VerdictResult.metrics). */
export interface VerdictMetric {
  name: string;
  /** null when the metric could not be computed (missing data). */
  value: number | null;
  /** null when the recorded threshold was not a finite number. */
  threshold: number | null;
  passed: boolean;
  /** "min" = higher is better, "max" = lower is better; open for new metrics. */
  direction: "min" | "max" | (string & {});
}

export interface Verdict {
  session_id?: string;
  verdict: string;
  thresholds?: unknown;
  interventions_count?: number;
  category?: "reproducibility" | "quality";
  /** Per-metric evidence; absent for runs that computed no calibration. */
  metrics?: VerdictMetric[] | null;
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

export interface DecisionRow {
  seq: number;
  created_at: string | null;
  kind: string;
  tool: string | null;
  action: string;
  inputs_hash: string | null;
  rationale: string;
  cost_usd: number;
  outcome: string;
  artifacts: string[];
  skill: string | null;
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
  tier: "core" | "optional";
  status: "approved" | "draft";
  selector_visible: boolean;
  parameter_count: number;
  passthrough_params: boolean;
  verdict_capable: boolean;
}

export interface PipelineListResponse {
  entries: PipelineSummary[];
  errors: { path: string; error: string }[];
}

export interface PipelineCatalogEntry {
  name: string;
  slug: string;
  description: string;
  latest_version: string;
  analysis_type: string;
  input_types: string[];
  reference_required: boolean;
  installed: boolean;
}

export interface PipelineCatalogResponse {
  entries: PipelineCatalogEntry[];
}

export interface PipelineRequestInput {
  name: string;
  revision?: string;
  analysis_type?: string;
  description?: string;
  input_types?: string[];
  reference_required?: boolean;
  organism_scope?: string[];
}

export interface PipelineRequestResult {
  entry: PipelineSummary;
  checks: Record<string, string>;
  warnings: string[];
}

export interface PipelineMutationResult {
  entry: PipelineSummary;
}

/** `GET /auth/me`: who the caller is, and whether a password is required at all. */
export interface AuthMe {
  ok: boolean;
  authenticated: boolean;
  /** Loopback deployment: no sign-in is needed (spec §3.2). */
  open_mode: boolean;
  /** Non-loopback without a valid session: the SPA must ask for a password. */
  auth_required: boolean;
  username: string | null;
  /**
   * No account exists yet: the SPA must offer to create one. Optional because
   * a server without first-run setup omits the field — read it as false.
   */
  setup_required?: boolean;
  /** A password account exists, so the settings dialog can change its password. */
  password_login?: boolean;
}

/** Body of `POST /auth/login`: a password session, optionally remembered. */
export interface LoginInput {
  username: string;
  password: string;
  /** Keep the cookie for 30 days instead of the browser session. */
  remember: boolean;
}

/** Body of `POST /auth/setup`: the first account of a fresh deployment. */
export interface SetupInput {
  username: string;
  password: string;
}

/** Body of `POST /auth/password`: rotate the password of the signed-in account. */
export interface PasswordChangeInput {
  current_password: string;
  new_password: string;
}

// -- system: version and self-update (plan 2026-11-13) ---------------------

/** `GET /system/version`: what this process runs, and how it is deployed. */
export interface SystemVersion {
  version: string;
  commit: string | null;
  /** When this process came up; a different value means a restart happened. */
  started_at: string;
  /** "native" (a git checkout) or "docker" (the container updates itself). */
  deploy: string;
}

/** `GET /system/update`: whether a newer image exists (the server caches 300 s). */
export interface UpdateCheckResponse {
  supported: boolean;
  /** null = unknown: the registry answered nothing usable, see `detail`. */
  available: boolean | null;
  image: string | null;
  current_digest: string | null;
  latest_digest: string | null;
  checked_at: string | null;
  /** Why checking is unsupported: "native" | "not-configured" | a server reason. */
  reason: string | null;
  detail: string | null;
}

/** `POST /system/update` (202): the drain finished and the updater was asked. */
export interface UpdateStartResponse {
  started: boolean;
  draining: boolean;
  active_sessions: number;
  detail?: string | null;
}

/** The updater's state machine (the shared state file). */
export type UpdateState =
  | "idle"
  | "pulling"
  | "restarting"
  | "verifying"
  | "done"
  | "failed"
  | "rolled_back";

/** `GET /system/update/status`: the state file of the running updater. */
export interface UpdateStatusResponse {
  state: UpdateState;
  started_at: string | null;
  finished_at: string | null;
  detail: string | null;
  target_digest: string | null;
  previous_digest: string | null;
}

export interface PilotStatus {
  mode: "pilot_single_user";
  actor: string;
  data_roots: DataRoot[];
  preflight_qc: boolean;
  sandbox: {
    enabled: boolean;
    allow_shell: boolean;
    memory_mb: number;
  };
}

export interface InboxItem {
  session_id: string;
  status: SessionStatus;
  mode: RunMode | null;
  task_text: string | null;
  actor: string | null;
  pending_type: string | null;
  /** Set for a notice (job done, schedule fired), absent for a decision. */
  notification_id?: number | null;
  interaction_type: InteractionType | null;
  content: unknown;
  waiting_since: string | null;
  age_hours: number;
}

export interface InboxResponse {
  items: InboxItem[];
  /** Decisions only: notices are facts, not people waiting. */
  waiting: number;
}

export interface DataRoot {
  label: string;
  path: string;
  exists: boolean;
  writable: boolean;
}

export interface DataListing {
  root: string;
  relative: string;
  path: string;
  entries: { name: string; relative: string; path: string }[];
}

export interface PipelineEstimate {
  pipeline: string;
  available: boolean;
  samples: number;
  seconds_min: number | null;
  seconds_max: number | null;
  seconds_median: number | null;
  source: string;
  note: string;
  version?: string;
  resources?: { cpus: number; memory_gb: number } | null;
}

export interface TaskAcceptance {
  status: string;
}

/** POST /sessions/{id}/pause: "pausing" until the drive reaches a boundary. */
export interface PauseResult {
  status: "pausing" | "paused";
}

/** POST /sessions/{id}/steer: the message is queued for the next step. */
export interface SteerResult {
  queued: boolean;
}

/** POST /sessions/{id}/rewind: the transcript was cut and the drive re-runs. */
export interface RewindResult {
  status: string;
}

// -- goals / todos / jobs / schedules (plans/2026-11-07-agent-platform.md Task 6) --

/** Goal lifecycle: one goal per session (`POST /sessions/{id}/goal`).
 *  A paused goal keeps its rounds and waits for `POST /sessions/{id}/goal/resume`. */
export type GoalPhase = "active" | "paused" | "blocked" | "complete";

export interface Goal {
  id: string;
  objective: string;
  phase: GoalPhase;
  /** Goal rounds already driven (`rounds += 1` per auto-continued turn). */
  rounds: number;
  max_rounds: number;
}

/** in_progress is the item the agent is on; only done counts as closed. */
export type TodoStatus = "pending" | "in_progress" | "done";

/** One checklist item written by the agent tool `todo_write`. */
export interface TodoItem {
  text: string;
  status: TodoStatus;
}

export interface TodosResponse {
  items: TodoItem[];
}

export type JobStatus = "running" | "done" | "failed";

/** `read_job` tool result. Jobs are process-local (max 8 concurrent); the SPA
 *  sees their lifecycle through the journal, not through this tool. */
export interface JobInfo {
  status: JobStatus;
  exit_code: number | null;
  output_tail: string;
}

/** One skill in the management list (the body is loaded on demand). */
export interface SkillItem {
  name: string;
  description: string;
  when: string;
  category: string;
  pipelines: string[];
  version: string;
  source: "bundled" | "user";
  path: string;
  enabled: boolean;
  pinned: boolean;
  required: boolean;
  unknown_pipelines: string[];
}

export interface SkillDetail extends SkillItem {
  body: string;
}

export interface SkillListResponse {
  skills: SkillItem[];
  roots: Record<string, string>;
}

export interface SkillInput {
  name: string;
  description: string;
  when?: string;
  category?: string;
  pipelines?: string[];
  version?: string;
  body: string;
}

export interface SkillUpdateInput {
  description?: string;
  when?: string;
  category?: string;
  pipelines?: string[];
  version?: string;
  body?: string;
}

/** Global policy change: enable/disable, pin or require a skill. */
export interface SkillPolicyInput {
  enabled?: boolean;
  pinned?: boolean;
  required?: boolean;
}

/** A skill as one session sees it: global row + this project's override. */
export interface SessionSkillView extends SkillItem {
  effective_enabled: boolean;
  session_override: "on" | "off" | null;
}

export interface SessionSkillsResponse {
  session_id: string;
  skills: SessionSkillView[];
}

export type UploadKind = "table" | "vcf" | "structure" | "fasta" | "text" | "binary";

export interface UploadItem {
  name: string;
  size: number;
  mtime: number;
  kind: UploadKind;
}

export interface UploadListResponse {
  session_id: string;
  root: string;
  files: UploadItem[];
}

export interface UploadResult {
  name: string;
  path: string;
  size: number;
  sha256: string;
  kind: UploadKind;
}

/** `GET /uploads/status`: how far an interrupted upload got. */
export interface UploadStatus {
  name: string;
  /** Bytes the server already holds: the offset a resumed upload sends from. */
  received: number;
  complete: boolean;
  size: number;
  sha256: string | null;
}

/** `POST /uploads/promote`: the uploads became the session's data directory. */
export interface PromoteUploadsResult {
  session_id: string;
  data_dir: string;
  moved: string[];
  files: number;
}

export interface PreviewTable {
  columns: string[];
  rows: string[][];
}

export interface PreviewVcf {
  meta: string[];
  columns: string[];
  rows: string[][];
}

export interface PreviewStructure {
  format: "pdb" | "mmcif";
  atoms: number;
  residues: number;
  chains: string[];
  /** Projected [x, y, z] points for the SVG viewer (server-side projection). */
  points: number[][];
  sequence?: string;
}

export interface PreviewFasta {
  records: { id: string; description: string; length: number; sequence_head: string }[];
}

export interface PreviewResponse {
  kind: UploadKind;
  name: string;
  size: number;
  truncated: boolean;
  note?: string;
  table?: PreviewTable;
  vcf?: PreviewVcf;
  structure?: PreviewStructure;
  fasta?: PreviewFasta;
  text?: { content: string };
}

/**
 * Server-published session kinds (`EVENT_KINDS` in `events.py`).
 */
export const EVENT_KINDS = [
  "stage",
  "agent_step",
  "pipeline_progress",
  // The compiled plan: the inspector draws its macro structure from it.
  "plan_compiled",
  "intervention",
  "hitl_pending",
  // A gate was answered (by the operator, another tab or the Auto preset).
  "hitl_resolved",
  "profile_report",
  "verdict",
  "error",
  // A truthful warning: a run accepted without an exit code is not a success.
  "warning",
  "done",
  // Recovery narrative (spec §4.6): what a restart found and settled.
  "recovery_started",
  "recovery_adopted",
  "recovery_resumed",
  "recovery_hitl",
  "assistant",
  // The live conversation: the operator's own message and the model's
  // commentary before a tool batch (both rendered as chat messages).
  "user_message",
  // A tool call the moment it starts (the result arrives as agent_step).
  "tool_started",
] as const;

export type EventKind = (typeof EVENT_KINDS)[number];
