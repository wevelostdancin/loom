/** Thin typed wrapper over the Loom HTTP API (same origin, cookie auth). */

import type {
  AgentMode,
  ArtifactItem,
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
  LlmSettingsView,
  LoginInput,
  PasswordChangeInput,
  PipelineCatalogResponse,
  PipelineEstimate,
  PipelineListResponse,
  PipelineMutationResult,
  PipelineRequestInput,
  PromotionListResponse,
  PipelineRequestResult,
  PilotStatus,
  PauseResult,
  RewindResult,
  SteerResult,
  SessionDetail,
  SessionEntitiesResponse,
  SessionFactsResponse,
  SessionTopicView,
  DataListing,
  DataRoot,
  SessionListResponse,
  SessionState,
  SessionStatus,
  SessionSummary,
  PreviewResponse,
  SessionSkillsResponse,
  SessionSkillView,
  SetupInput,
  SkillDetail,
  SkillInput,
  SkillListResponse,
  SkillPolicyInput,
  SkillUpdateInput,
  SystemVersion,
  UpdateCheckResponse,
  UpdateStartResponse,
  UpdateStatusResponse,
  PromoteUploadsResult,
  UploadListResponse,
  UploadStatus,
  UploadResult,
  TaskAcceptance,
  TodosResponse,
  TopicCreateInput,
  TopicEntitiesResponse,
  TopicListResponse,
  TopicView,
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

/**
 * Encode a file key as a safe path.
 *
 * The kind decides the route: a `workspace` row is a file a step wrote into the
 * session workspace (a plot, a notebook) and the workspace route serves it;
 * every other kind is a registered artifact under `runs/{session_id}/…`. Both
 * encode each segment, never the separators.
 *
 * Without a kind the key itself decides: only this session's own run directory
 * can hold artifacts. A workspace file the agent put in a `runs/` directory of
 * its own is not an artifact key — the artifact route only serves the keys of
 * the artifact table and answers 404 for it.
 */
export function artifactPath(sessionId: string, key: string, kind?: string): string {
  const encoded = key.split("/").map(encodeURIComponent).join("/");
  const artifactKey =
    kind === undefined ? key.startsWith(`runs/${sessionId}/`) : kind !== "workspace";
  const base = artifactKey ? "artifacts" : "workspace";
  return `/sessions/${encodeURIComponent(sessionId)}/${base}/${encoded}`;
}

/** One session's portable zip: report, verdict, artifacts, workspace, journal. */
export function exportPath(sessionId: string): string {
  return `/sessions/${encodeURIComponent(sessionId)}/export`;
}

/** Every session in one zip (the export page's "download all"). */
export const EXPORT_ALL_PATH = "/export/all";

export const api = {
  me: () => request<AuthMe>("/auth/me"),

  login: (input: LoginInput) =>
    request<{ ok: boolean; open_mode: boolean }>("/auth/login", {
      method: "POST",
      body: JSON.stringify(input),
    }),

  /** First-run account creation: sets the session cookie like a sign-in. */
  setup: (input: SetupInput) =>
    request<{ ok: boolean; username: string }>("/auth/setup", {
      method: "POST",
      body: JSON.stringify(input),
    }),

  /** Rotate the password of the signed-in account; the server refreshes the cookie. */
  changePassword: (input: PasswordChangeInput) =>
    request<{ ok: boolean }>("/auth/password", {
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
    agent_mode?: AgentMode;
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
      agent_mode?: AgentMode;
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

  // -- system: version and self-update (plan 2026-11-13) ------------------

  systemVersion: () => request<SystemVersion>("/system/version"),

  /** Read-only check; `refresh` bypasses the server's 300 s cache. */
  updateCheck: (refresh = false) =>
    request<UpdateCheckResponse>(`/system/update${query({ refresh: refresh ? "1" : undefined })}`),

  /** Drain the running sessions, then ask the updater to pull and restart. */
  startUpdate: () => request<UpdateStartResponse>("/system/update", { method: "POST" }),

  updateStatus: () => request<UpdateStatusResponse>("/system/update/status"),

  inbox: () => request<InboxResponse>("/inbox"),

  dismissNotification: (id: number) =>
    request<{ dismissed: number }>(
      `/inbox/notifications/${encodeURIComponent(String(id))}/dismiss`,
      {
        method: "POST",
      },
    ),

  clearNotifications: (sessionId?: string) =>
    request<{ dismissed: number }>(`/inbox/clear${query({ session_id: sessionId })}`, {
      method: "POST",
    }),

  dataRoots: () => request<{ roots: DataRoot[]; enabled: boolean }>("/data/roots"),

  browseData: (root: string, path = "") =>
    request<DataListing>("/data/browse" + query({ root, path })),

  estimate: (name: string) =>
    request<PipelineEstimate>("/pipelines/" + encodeURIComponent(name) + "/estimate"),

  exportUrl: (id: string) => "/sessions/" + encodeURIComponent(id) + "/export",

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

  // `core` is a production-readiness promise: the server refuses a manifest
  // with no calibrated thresholds or placeholder outputs unless the operator
  // acknowledges the risk explicitly (409 otherwise).
  promotePipeline: (name: string, acknowledgeUnverified = false) =>
    request<PipelineMutationResult>("/pipelines/" + encodeURIComponent(name) + "/promote", {
      method: "POST",
      body: JSON.stringify({ acknowledge_unverified: acknowledgeUnverified }),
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

  /**
   * The corpus a session wrote, for a session that has no topic: the Explore
   * panes show it instead of an empty "not linked to a topic" state.
   */
  sessionEntities: (id: string, kind?: string) =>
    request<SessionEntitiesResponse>(
      `/sessions/${encodeURIComponent(id)}/corpus${query({ kind })}`,
    ),

  /** Point a session at a research topic (an append-only session fact). */
  attachTopic: (id: string, topicId: string) =>
    request<SessionTopicView>(`/sessions/${encodeURIComponent(id)}/topic`, {
      method: "POST",
      body: JSON.stringify({ topic_id: topicId }),
    }),

  sessionFacts: (id: string) =>
    request<SessionFactsResponse>(`/sessions/${encodeURIComponent(id)}/facts`),

  /** Promotions of one session waiting for a human decision. */
  promotions: (sessionId: string, status = "pending") =>
    request<PromotionListResponse>(`/corpus/promotions${query({ session_id: sessionId, status })}`),

  /** Approve one promotion: writes the skill/manifest and its provenance. */
  approvePromotion: (proposalId: string) =>
    request<{ proposal_id: string; status: string; target: string; target_path: string }>(
      `/corpus/promote/${encodeURIComponent(proposalId)}/approve`,
      { method: "POST" },
    ),

  /** The rendered research report of an Explore session (markdown text). */
  researchReport: (id: string) =>
    request<string>(`/sessions/${encodeURIComponent(id)}/report/research`),

  // -- goal / todos (Task 6) ---------------------------------------------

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

  /** Pause the goal; a running drive also stops at its next step boundary. */
  pauseGoal: (id: string) =>
    request<Goal>(`/sessions/${encodeURIComponent(id)}/goal/pause`, { method: "POST" }),

  resumeGoal: (id: string) =>
    request<Goal>(`/sessions/${encodeURIComponent(id)}/goal/resume`, { method: "POST" }),

  todos: (id: string) => request<TodosResponse>(`/sessions/${encodeURIComponent(id)}/todos`),

  // -- skills policy, per-session toggles (catalog §A) --------------------

  setSkillPolicy: (name: string, body: SkillPolicyInput) =>
    request<SkillDetail>("/skills/" + encodeURIComponent(name), {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  sessionSkills: (id: string) =>
    request<SessionSkillsResponse>(`/sessions/${encodeURIComponent(id)}/skills`),

  setSessionSkill: (id: string, name: string, enabled: boolean) =>
    request<SessionSkillView>(
      `/sessions/${encodeURIComponent(id)}/skills/${encodeURIComponent(name)}`,
      { method: "PATCH", body: JSON.stringify({ enabled }) },
    ),

  // -- uploads and previews (catalog §B) ---------------------------------

  uploads: (id: string) => request<UploadListResponse>(`/uploads${query({ session_id: id })}`),

  previewUpload: (id: string, name: string, limit = 200) =>
    request<PreviewResponse>(
      `/uploads/${encodeURIComponent(id)}/${encodeURIComponent(name)}/preview${query({ limit })}`,
    ),

  deleteUpload: (id: string, name: string) =>
    request<{ deleted: string }>(`/uploads${query({ session_id: id, name })}`, {
      method: "DELETE",
    }),

  /** Make the session's uploads its input directory (only before it starts). */
  promoteUploads: (id: string, names?: string[]) =>
    request<PromoteUploadsResult>(`/uploads/promote${query({ session_id: id })}`, {
      method: "POST",
      body: JSON.stringify({ names: names ?? null }),
    }),
};

/** Same-origin URL of an uploaded file (download link, iframe, new tab). */
export function uploadUrl(sessionId: string, name: string): string {
  return `/uploads/${encodeURIComponent(sessionId)}/${encodeURIComponent(name)}`;
}
/** Bytes per request. Small enough to resume cheaply, large enough for few round trips. */
export const UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024;

/** How many times one chunk is retried before the upload gives up. */
const UPLOAD_RETRIES = 3;

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Send one file to the server in resumable chunks.
 *
 * A cancelled or failed transfer leaves the acknowledged bytes on the server:
 * the next call asks /uploads/status for the offset and continues from there,
 * so a dropped connection never restarts a multi-gigabyte FASTQ from zero.
 * Chunk offsets are the resume protocol; a mismatch answers 409 with the
 * offset the server actually holds, and the loop re-reads it.
 */
export async function uploadFile(
  sessionId: string,
  file: File,
  options: {
    onProgress?: (loaded: number, total: number) => void;
    signal?: AbortSignal;
    replace?: boolean;
  } = {},
): Promise<UploadResult> {
  const { onProgress, signal, replace } = options;
  const total = file.size;
  const queryBase = { session_id: sessionId, name: file.name };

  const status = await request<UploadStatus>(`/uploads/status${query(queryBase)}`);
  if (status.complete && !replace) {
    // Already finished: complete is idempotent and returns the same payload.
    onProgress?.(total, total);
    return request<UploadResult>(`/uploads/complete${query(queryBase)}`, { method: "POST" });
  }
  if (status.complete && replace) {
    await request<{ deleted: string }>(`/uploads${query(queryBase)}`, { method: "DELETE" });
  }

  let offset = status.complete ? 0 : status.received;
  onProgress?.(offset, total);
  while (offset < total) {
    const end = Math.min(offset + UPLOAD_CHUNK_BYTES, total);
    const body = file.slice(offset, end);
    let attempt = 0;
    for (;;) {
      try {
        const answer = await request<{ received: number }>(
          `/uploads/chunk${query({ ...queryBase, offset, total })}`,
          { method: "POST", body, signal },
        );
        offset = answer.received;
        break;
      } catch (reason) {
        if (signal?.aborted) throw reason;
        if (reason instanceof ApiError && reason.status === 409) {
          // Another writer or a retried chunk moved the offset: trust the server.
          const current = await request<UploadStatus>(`/uploads/status${query(queryBase)}`);
          offset = current.received;
          break;
        }
        attempt += 1;
        if (attempt > UPLOAD_RETRIES) throw reason;
        await sleep(250 * attempt);
      }
    }
    onProgress?.(offset, total);
  }

  return request<UploadResult>(
    `/uploads/complete${query({ ...queryBase, total, replace: replace ? "1" : "0" })}`,
    { method: "POST", signal },
  );
}

export type { SessionSummary };
