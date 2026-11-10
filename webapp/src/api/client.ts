/** Thin typed wrapper over the Loom HTTP API (same origin, cookie auth). */

import type {
  ArtifactItem,
  AssistantKind,
  AssistantOutput,
  AuthMe,
  BatchItem,
  BatchSummary,
  CostSummary,
  Goal,
  HitlProfile,
  HitlResult,
  InboxResponse,
  JournalPage,
  LlmSettingsInput,
  LegacyAgentMode,
  LlmSettingsView,
  LoginInput,
  PipelineCatalogResponse,
  PipelineEstimate,
  PipelineListResponse,
  PipelineMutationResult,
  PipelineRequestInput,
  PipelineRequestResult,
  PilotStatus,
  PauseResult,
  RewindResult,
  SteerResult,
  RetentionManifest,
  Schedule,
  ScheduleInput,
  SessionDetail,
  SessionFactsResponse,
  SessionTopicView,
  DataListing,
  DataRoot,
  ShareLink,
  SessionListResponse,
  SessionState,
  SessionStatus,
  SessionSummary,
  SkillDetail,
  SkillInput,
  SkillListResponse,
  SkillUpdateInput,
  TaskAcceptance,
  TodosResponse,
  TopicCreateInput,
  TopicEntitiesResponse,
  TopicListResponse,
  TopicView,
  UpdateCheck,
  UpdateResult,
  Verdict,
} from "./types";

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (init?.body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    ...init,
    credentials: "same-origin",
    headers: { ...headers, ...(init?.headers as Record<string, string> | undefined) },
  });
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = (await response.json()) as { detail?: unknown };
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      // Non-JSON error bodies (proxies, 502 pages) keep the status line.
    }
    throw new ApiError(response.status, detail);
  }
  if (response.status === 204) return undefined as T;
  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) return (await response.json()) as T;
  return (await response.text()) as T;
}

export interface SessionQuery {
  status?: SessionStatus;
  q?: string;
  limit?: number;
  offset?: number;
}

function query(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

/** Encode an artifact key (`runs/<sid>/report.md`) as a safe path. */
export function artifactPath(sessionId: string, key: string): string {
  const encoded = key.split("/").map(encodeURIComponent).join("/");
  return `/sessions/${encodeURIComponent(sessionId)}/artifacts/${encoded}`;
}

export const api = {
  me: () => request<AuthMe>("/auth/me"),

  login: (input: LoginInput) =>
    request<{ ok: boolean; open_mode: boolean }>("/auth/login", {
      method: "POST",
      body: JSON.stringify(input),
    }),

  /** Launch link (`#token=…`): exchange the fragment token for a session cookie. */
  exchangeToken: (token: string) =>
    request<{ ok: boolean; open_mode: boolean }>("/auth/session", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),

  logout: () => request<{ ok: boolean }>("/auth/logout", { method: "POST" }),

  /** Update check the banner reads: one call on open, then every six hours. */
  updateCheck: () => request<UpdateCheck>("/system/update-check"),

  /** Runs the managed update (`scripts/update.sh`); the server restarts after it. */
  runUpdate: () => request<UpdateResult>("/system/update", { method: "POST" }),

  /** Liveness probe: polled while the updated server restarts. */
  health: () => request<{ status: string }>("/health"),

  sessions: (params: SessionQuery = {}) =>
    request<SessionListResponse>(`/sessions${query({ ...params })}`),

  session: (id: string) => request<SessionDetail>(`/sessions/${encodeURIComponent(id)}`),

  state: (id: string) => request<SessionState>(`/sessions/${encodeURIComponent(id)}/state`),

  journal: (id: string, after = 0, limit = 500) =>
    request<JournalPage>(`/sessions/${encodeURIComponent(id)}/journal${query({ after, limit })}`),

  verdict: (id: string) => request<Verdict>(`/sessions/${encodeURIComponent(id)}/verdict`),

  artifacts: (id: string) =>
    request<{ items: ArtifactItem[] }>(`/sessions/${encodeURIComponent(id)}/artifacts`),

  createSession: (body: {
    task_text?: string;
    analysis_yaml?: string;
    mode?: "reproduce" | "explore";
    agent_mode?: LegacyAgentMode;
    data_dir?: string;
  }) =>
    request<{ session_id: string }>("/sessions", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  submitTask: (
    id: string,
    body: {
      task_text?: string;
      analysis_yaml?: string;
      mode?: "reproduce" | "explore";
      agent_mode?: LegacyAgentMode;
      data_dir?: string;
    },
  ) =>
    request<TaskAcceptance>(`/sessions/${encodeURIComponent(id)}/task`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  continueSession: (id: string, taskText: string) =>
    request<TaskAcceptance>(`/sessions/${encodeURIComponent(id)}/messages`, {
      method: "POST",
      body: JSON.stringify({ task_text: taskText }),
    }),

  /** Flip the HITL toggle of a live session (spec §3.2); applies next step. */
  setHitl: (id: string, profile: HitlProfile) =>
    request<HitlResult>(`/sessions/${encodeURIComponent(id)}/hitl`, {
      method: "PATCH",
      body: JSON.stringify({ profile }),
    }),

  pauseSession: (id: string) =>
    request<PauseResult>(`/sessions/${encodeURIComponent(id)}/pause`, { method: "POST" }),

  resumeSession: (id: string) =>
    request<{ status: string }>(`/sessions/${encodeURIComponent(id)}/resume`, { method: "POST" }),

  steerSession: (id: string, text: string) =>
    request<SteerResult>(`/sessions/${encodeURIComponent(id)}/steer`, {
      method: "POST",
      body: JSON.stringify({ text }),
    }),

  rewindSession: (id: string) =>
    request<RewindResult>(`/sessions/${encodeURIComponent(id)}/rewind`, { method: "POST" }),

  llmSettings: () => request<LlmSettingsView>("/settings/llm"),

  saveLlmSettings: (body: LlmSettingsInput) =>
    request<LlmSettingsView>("/settings/llm", {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  testLlmSettings: (body: LlmSettingsInput) =>
    request<{ ok: boolean; detail: string }>("/settings/llm/test", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  pilot: () => request<PilotStatus>("/pilot"),

  inbox: () => request<InboxResponse>("/inbox"),

  dataRoots: () => request<{ roots: DataRoot[]; enabled: boolean }>("/data/roots"),

  browseData: (root: string, path = "") =>
    request<DataListing>("/data/browse" + query({ root, path })),

  estimate: (name: string) =>
    request<PipelineEstimate>("/pipelines/" + encodeURIComponent(name) + "/estimate"),

  demo: () => request<{ session_id: string }>("/demo", { method: "POST" }),

  createShare: (id: string, ttlDays = 0) =>
    request<{ token: string; url_path: string; expires_at: string; ttl_days: number }>(
      "/sessions/" + encodeURIComponent(id) + "/share",
      { method: "POST", body: JSON.stringify({ ttl_days: ttlDays }) },
    ),

  shares: (id: string) =>
    request<{ items: ShareLink[] }>("/sessions/" + encodeURIComponent(id) + "/shares"),

  revokeShares: (id: string) =>
    request<{ revoked: number }>("/sessions/" + encodeURIComponent(id) + "/shares", {
      method: "DELETE",
    }),

  exportUrl: (id: string) => "/sessions/" + encodeURIComponent(id) + "/export",

  assistantDesign: (body: {
    task_text?: string;
    analysis_yaml?: string;
    data_dir?: string;
    question?: string;
  }) =>
    request<AssistantOutput>("/assistant/design", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  sessionAssistant: (
    id: string,
    kind: AssistantKind,
    body: { task_text?: string; analysis_yaml?: string; data_dir?: string; question?: string },
  ) =>
    request<AssistantOutput>("/sessions/" + encodeURIComponent(id) + "/assistant/" + kind, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  assistantOutputs: (id: string) =>
    request<{ items: AssistantOutput[] }>("/sessions/" + encodeURIComponent(id) + "/assistant"),

  assistantOutput: (id: string) => request<AssistantOutput>("/assistant/" + encodeURIComponent(id)),

  retention: (olderThanDays = 0) =>
    request<RetentionManifest>("/retention" + query({ older_than_days: olderThanDays })),

  retentionSweep: (body: { older_than_days?: number; dry_run?: boolean; confirm?: boolean }) =>
    request<RetentionManifest>("/retention/sweep", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  approve: (id: string, type: string, content?: unknown) =>
    request<{ status: string }>(`/sessions/${encodeURIComponent(id)}/approve`, {
      method: "POST",
      body: JSON.stringify({ type, content: content ?? null }),
    }),

  reject: (id: string, type: string, comment: string) =>
    request<{ status: string }>(`/sessions/${encodeURIComponent(id)}/reject`, {
      method: "POST",
      body: JSON.stringify({ type, comment }),
    }),

  cancelSession: (id: string) =>
    request<{ session_id: string; status: SessionStatus }>(
      `/sessions/${encodeURIComponent(id)}/cancel`,
      { method: "POST" },
    ),

  report: (id: string) => request<string>(`/sessions/${encodeURIComponent(id)}/report`),

  cost: (id: string) => request<CostSummary>(`/sessions/${encodeURIComponent(id)}/cost`),

  pipelines: () => request<PipelineListResponse>("/pipelines"),

  pipelineCatalog: (q = "") =>
    request<PipelineCatalogResponse>("/pipelines/catalog" + query({ q })),

  requestPipeline: (body: PipelineRequestInput) =>
    request<PipelineRequestResult>("/pipelines/requests", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  approvePipeline: (name: string) =>
    request<PipelineMutationResult>("/pipelines/" + encodeURIComponent(name) + "/approve", {
      method: "POST",
    }),

  promotePipeline: (name: string) =>
    request<PipelineMutationResult>("/pipelines/" + encodeURIComponent(name) + "/promote", {
      method: "POST",
    }),

  batches: (limit = 20) => request<{ items: BatchSummary[] }>(`/batches${query({ limit })}`),

  batch: (id: string) =>
    request<{
      batch_id: string;
      counts: Record<string, number>;
    }>(`/batch/${encodeURIComponent(id)}`),

  batchItems: (id: string) =>
    request<{ batch_id: string; items: BatchItem[] }>(`/batch/${encodeURIComponent(id)}/items`),

  cancelBatch: (id: string) =>
    request<{ batch_id: string; cancelled: number }>(`/batch/${encodeURIComponent(id)}/cancel`, {
      method: "POST",
    }),

  createBatch: (analysisYamls: string[]) =>
    request<{ batch_id: string; session_ids: string[] }>("/batch", {
      method: "POST",
      body: JSON.stringify({ analysis_yamls: analysisYamls }),
    }),

  skills: () => request<SkillListResponse>("/skills"),

  skill: (name: string) => request<SkillDetail>("/skills/" + encodeURIComponent(name)),

  createSkill: (body: SkillInput) =>
    request<SkillDetail>("/skills", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  updateSkill: (name: string, body: SkillUpdateInput) =>
    request<SkillDetail>("/skills/" + encodeURIComponent(name), {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  toggleSkill: (name: string, enabled: boolean) =>
    request<SkillDetail>("/skills/" + encodeURIComponent(name), {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    }),

  deleteSkill: (name: string) =>
    request<{ deleted: string; trash: string }>("/skills/" + encodeURIComponent(name), {
      method: "DELETE",
    }),

  // -- research corpus and topics (spec §4.1) -----------------------------

  topics: () => request<TopicListResponse>("/corpus/topics"),

  createTopic: (body: TopicCreateInput) =>
    request<TopicView>("/corpus/topics", { method: "POST", body: JSON.stringify(body) }),

  /** The accumulated corpus of a topic; `kind` narrows it to one entity kind. */
  topicEntities: (id: string, kind?: string) =>
    request<TopicEntitiesResponse>(
      `/corpus/topics/${encodeURIComponent(id)}/entities${query({ kind })}`,
    ),

  /** Point a session at a research topic (an append-only session fact). */
  attachTopic: (id: string, topicId: string) =>
    request<SessionTopicView>(`/sessions/${encodeURIComponent(id)}/topic`, {
      method: "POST",
      body: JSON.stringify({ topic_id: topicId }),
    }),

  sessionFacts: (id: string) =>
    request<SessionFactsResponse>(`/sessions/${encodeURIComponent(id)}/facts`),

  /** The rendered research report of an Explore session (markdown text). */
  researchReport: (id: string) =>
    request<string>(`/sessions/${encodeURIComponent(id)}/report/research`),

  // -- goal / todos / schedules (Task 6) ----------------------------------

  goal: (id: string) => request<Goal | null>(`/sessions/${encodeURIComponent(id)}/goal`),

  setGoal: (id: string, objective: string) =>
    request<Goal>(`/sessions/${encodeURIComponent(id)}/goal`, {
      method: "POST",
      body: JSON.stringify({ objective }),
    }),

  closeGoal: (id: string) =>
    request<{ phase: "complete" }>(`/sessions/${encodeURIComponent(id)}/goal/close`, {
      method: "POST",
    }),

  todos: (id: string) => request<TodosResponse>(`/sessions/${encodeURIComponent(id)}/todos`),

  schedules: async () => (await request<{ items: Schedule[] }>("/schedules")).items,

  createSchedule: (body: ScheduleInput) =>
    request<Schedule>("/schedules", { method: "POST", body: JSON.stringify(body) }),

  deleteSchedule: (id: string) =>
    request<{ ok: true }>("/schedules/" + encodeURIComponent(id), { method: "DELETE" }),
};

export type { SessionSummary };
