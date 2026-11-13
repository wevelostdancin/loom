/**
 * Fixture-backed HTTP API for the visual suite.
 *
 * The SPA talks to a same-origin JSON/SSE API (`src/api/client.ts`) that a dev
 * proxy forwards to the Python server. Screenshots must not depend on a running
 * Loom server, its data directory or Nextflow state, so every API path is
 * answered here from `fixtures/`. Static assets and Vite modules pass through.
 *
 * An API path nobody stubbed is recorded in `unhandled` and answered with 404,
 * so a fixture gap fails the scene instead of silently rendering an empty shell.
 */

import { readFileSync } from "node:fs";

import type { Page, Route } from "@playwright/test";

import type {
  ArtifactItem,
  BatchItem,
  BatchSummary,
  CorpusEntity,
  CostSummary,
  DataRoot,
  Pending,
  PipelineSummary,
  SessionDetail,
  SessionEvent,
  SessionSummary,
  TopicSummary,
} from "../../../src/api/types";

export const DONE_ID = "demo-done-0001";
export const WAIT_ID = "demo-wait-0002";
/** A conversation (no plan, no report) — only scenes that opt in get it. */
export const CHAT_ID = "demo-chat-0005";
/** An Explore session (research panes, research report) — opt-in like the chat. */
export const EXPLORE_ID = "demo-explore-0006";
/** An Explore session without a topic: its panes read the session's own corpus. */
export const EXPLORE_NO_TOPIC_ID = "demo-explore-0007";

const CONVERSATION: SessionSummary = {
  session_id: CHAT_ID,
  status: "done",
  source: "interactive",
  batch_id: null,
  task_text: "привет",
  created_at: "2026-10-20T09:00:00Z",
  updated_at: "2026-10-20T09:05:00Z",
  pending_type: null,
  has_report: false,
  mode: "explore",
  agent_mode: "auto",
  hitl_profile: "smart",
  actor: "pilot",
  pipeline_name: null,
  data_dir: null,
};

const EXPLORE_SESSION: SessionSummary = {
  session_id: EXPLORE_ID,
  status: "done",
  source: "interactive",
  batch_id: null,
  task_text: "Собрать корпус по солевому стрессу риса",
  created_at: "2026-10-18T09:30:00Z",
  updated_at: "2026-10-18T12:10:00Z",
  pending_type: null,
  has_report: false,
  mode: "explore",
  agent_mode: "explore",
  hitl_profile: "smart",
  actor: "pilot",
  pipeline_name: null,
  data_dir: "/data/rice",
};

const EXPLORE_NO_TOPIC: SessionSummary = {
  session_id: EXPLORE_NO_TOPIC_ID,
  status: "done",
  source: "interactive",
  batch_id: null,
  task_text: "Проверить гипотезу без темы",
  created_at: "2026-10-18T09:30:00Z",
  updated_at: "2026-10-18T10:10:00Z",
  pending_type: null,
  has_report: false,
  mode: "explore",
  agent_mode: "explore",
  hitl_profile: "smart",
  actor: "pilot",
  pipeline_name: null,
  data_dir: null,
};

const read = (name: string): string =>
  readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8");

const REPORT = read("report.md");
const RESEARCH_REPORT = read("research-report.md");
/** Fixture shapes mirror `src/api/types.ts`; the JSON is data, not a contract. */
const data = JSON.parse(read("data.json")) as {
  sessions: SessionSummary[];
  events: Record<string, Omit<SessionEvent, "created_at">[]>;
  cost: CostSummary;
  verdict: SessionDetail["verdict"];
  pending: SessionDetail["pending"];
  pipelines: PipelineSummary[];
  batches: BatchSummary[];
  batchItems: BatchItem[];
  topics: TopicSummary[];
  corpus: Record<string, CorpusEntity[]>;
};
/** Skills are small enough to inline: no fixture file is needed. */
const SKILLS = [
  {
    name: "fastq-qc",
    description: "Read-level QC of FASTQ before assembly",
    when: "Short reads",
    category: "qc",
    pipelines: ["fastq-qc-local"],
    version: "1",
    source: "bundled" as const,
    path: "/app/skills/fastq-qc/SKILL.md",
    enabled: true,
    pinned: true,
    required: true,
    unknown_pipelines: [],
  },
  {
    name: "my-qc",
    description: "My own QC recipe",
    when: "FASTQ arrives",
    category: "qc",
    pipelines: [],
    version: "1",
    source: "user" as const,
    path: "/home/loom/.loom/skills/my-qc/SKILL.md",
    enabled: false,
    pinned: false,
    required: false,
    unknown_pipelines: [],
  },
];

/** Mounted data roots: the pilot status counts them, the picker browses them. */
const DATA_ROOTS: DataRoot[] = [
  { label: "Локальные данные", path: "/data/rice", exists: true, writable: false },
  { label: "Песочница", path: "/data/sandbox", exists: true, writable: true },
];

/** Uploads of the finished session (the file viewer scene). */
const UPLOADS = [
  { name: "counts.csv", size: 2048, mtime: 1761000000, kind: "table" as const },
  { name: "variants.vcf", size: 8192, mtime: 1761000100, kind: "vcf" as const },
  { name: "reads.fastq.gz", size: 1048576, mtime: 1761000200, kind: "binary" as const },
];

const PREVIEWS: Record<string, unknown> = {
  "counts.csv": {
    kind: "table",
    name: "counts.csv",
    size: 2048,
    truncated: false,
    table: {
      columns: ["gene", "control", "treated"],
      rows: [
        ["Os01g0100100", "128", "412"],
        ["Os01g0100200", "87", "95"],
        ["Os01g0100300", "12", "9"],
      ],
    },
  },
  "variants.vcf": {
    kind: "vcf",
    name: "variants.vcf",
    size: 8192,
    truncated: true,
    vcf: {
      meta: ["##fileformat=VCFv4.2", "##contig=<ID=chr1,length=43270923>"],
      columns: ["CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"],
      rows: [
        ["chr1", "10177", ".", "A", "AC", "31.4", "PASS", "DP=12"],
        ["chr1", "10235", ".", "T", "C", "44.9", "PASS", "DP=18"],
      ],
    },
  },
  "reads.fastq.gz": {
    kind: "binary",
    name: "reads.fastq.gz",
    size: 1048576,
    truncated: false,
    note: "gzip: распаковать, чтобы посмотреть",
  },
};

/** Goal / todos (Task 6): small enough to inline like skills. */
const GOAL = {
  id: "goal-1",
  objective: "Собрать rnaseq-отчёт по 12 образцам",
  phase: "active",
  rounds: 1,
  max_rounds: 32,
};
const TODOS = {
  items: [
    { text: "Профилировать входные данные", status: "done" },
    { text: "Утвердить план анализа", status: "done" },
    { text: "Проверить отчёт перед отправкой", status: "pending" },
  ],
};
/**
 * Paths the SPA owns; everything else is a static asset.
 *
 * The list must cover every prefix `src/api/client.ts` and `src/lib/sse.ts`
 * call: a prefix missing here sends the request to the dev server, where it
 * 404s outside the `unhandled` ledger — a fixture gap that the "every API call
 * must be stubbed" assertion cannot see (uploads and the pilot status used to
 * be exactly that).
 */
const API_PATH =
  /^\/(auth|sessions|corpus|pipelines|batches|batch|settings|health|ready|metrics|skills|inbox|export|uploads|data|pilot|events|system)\b/;

const BATCH_ID = data.batches[0]?.batch_id ?? "batch-7f21";

/** Scene-level gate override (an irreversible effect approval). */
let pendingOverride: Pending | null = null;

/** Journal events carry a fixed timestamp so the log column is deterministic. */
function events(sessionId: string): SessionEvent[] {
  if (sessionId === EXPLORE_ID) {
    return [
      { seq: 1, kind: "agent_step", payload: { tool: "read_article", outcome: "ok" } },
      { seq: 2, kind: "agent_step", payload: { tool: "corpus_add", outcome: "ok" } },
      { seq: 3, kind: "done", payload: { status: "done", analysis: false } },
    ].map((event) => ({
      ...event,
      created_at: `2026-10-18T12:0${event.seq}:00Z`,
    })) as SessionEvent[];
  }
  if (sessionId === CHAT_ID) {
    return [
      { seq: 1, kind: "assistant", payload: { text: "Привет!" } },
      { seq: 2, kind: "done", payload: { status: "done", analysis: false } },
    ].map((event) => ({
      ...event,
      created_at: `2026-10-20T09:${String(10 + event.seq).padStart(2, "0")}:00Z`,
    })) as SessionEvent[];
  }
  return (data.events[sessionId] ?? []).map((event) => ({
    ...event,
    created_at: `2026-10-20T09:${String(10 + event.seq).padStart(2, "0")}:00Z`,
  }));
}

function artifacts(sessionId: string): ArtifactItem[] {
  // A conversation produces no run artifacts, so it has no report to download.
  if (sessionId === CHAT_ID) return [];
  if (sessionId === EXPLORE_ID) {
    return [
      {
        kind: "metrics",
        key: `runs/${sessionId}/metrics.json`,
        exists: true,
        size: 1_024,
      },
      {
        kind: "script",
        key: `runs/${sessionId}/scripts/deseq_salt.py`,
        exists: true,
        size: 4_096,
      },
    ];
  }
  return [
    { kind: "report", key: `runs/${sessionId}/report.md`, exists: true, size: 2_048 },
    { kind: "verdict", key: `runs/${sessionId}/verdict.json`, exists: true, size: 512 },
    { kind: "log", key: `runs/${sessionId}/nextflow.log`, exists: true, size: 48_213 },
    { kind: "metrics", key: `runs/${sessionId}/metrics.json`, exists: false, size: null },
  ];
}

function summaryOf(sessionId: string, extra: SessionSummary[] = []): SessionSummary | undefined {
  return [...data.sessions, ...extra].find((item) => item.session_id === sessionId);
}

function detail(
  sessionId: string,
  status?: SessionDetail["session"]["status"],
  extra: SessionSummary[] = [],
): SessionDetail {
  const journal = events(sessionId);
  const waiting = sessionId === WAIT_ID;
  const summary = summaryOf(sessionId, extra)!;
  return {
    session: status ? { ...summary, status } : summary,
    analysis_yaml: "analysis_yaml: rnaseq-de\nsamples: 12\n",
    pending: waiting ? (pendingOverride ?? data.pending) : null,
    verdict: waiting ? null : data.verdict,
    cost: data.cost,
    artifacts: artifacts(sessionId),
    event_count: journal.length,
    last_seq: journal.at(-1)?.seq ?? 0,
  };
}

export interface Stub {
  /** API requests no route answered, as `METHOD /path`. */
  unhandled: string[];
}

export async function stubApi(
  page: Page,
  options: {
    authenticated?: boolean;
    /** Loopback deployment: `/auth/me` reports open mode, no password needed. */
    openMode?: boolean;
    /** No account exists yet: the SPA shows the first-run setup card. */
    setupRequired?: boolean;
    /** A password account exists: the settings dialog can change its password. */
    passwordLogin?: boolean;
    status?: SessionDetail["session"]["status"];
    /** Adds a finished conversation (no plan, no report) to the fixtures. */
    conversation?: boolean;
    /** Adds a finished Explore session (research panes) to the fixtures. */
    explore?: boolean;
    /** Adds an Explore session without a topic (session corpus fallback). */
    exploreNoTopic?: boolean;
    /** How many data roots the pilot reports (the welcome status and picker). */
    dataRoots?: number;
    /** Replace the pending gate of WAIT_ID with an irreversible effect approval. */
    effectApproval?: boolean;
  } = {},
): Promise<Stub> {
  const unhandled: string[] = [];
  // A gate whose approve cannot be undone: the Y shortcut must ask twice.
  pendingOverride = options.effectApproval
    ? {
        type: "effect_approval",
        interaction_type: "approval",
        content: {
          tool: "bash",
          arguments: { command: "rm -rf runs/demo-done-0001" },
          risk: "high",
          findings: ["удаление артефактов прогона"],
        },
        created_at: "2026-10-20T09:11:00Z",
      }
    : null;
  // The server's auth state changes when a scene sets a password: the SPA
  // re-probes `/auth/me` after `POST /auth/setup`, so the stub must answer like
  // the real server would or the card would never give way to the shell.
  let authenticated = options.authenticated ?? true;
  let setupRequired = options.setupRequired ?? false;
  let passwordLogin = options.passwordLogin ?? authenticated;
  // A scene may declare a live drive (`status`). The detail snapshot, the
  // authoritative `/state` resync and the flow-control answers must agree on
  // it: otherwise the SPA's poll undoes an optimistic pause/resume, and the
  // composer loses the steer channel. `POST pause|resume` moves it, as the
  // server does.
  let driveStatus = options.status;
  const extra = [
    ...(options.conversation ? [CONVERSATION] : []),
    ...(options.explore ? [EXPLORE_SESSION] : []),
    ...(options.exploreNoTopic ? [EXPLORE_NO_TOPIC] : []),
  ];
  const json = (route: Route, body: unknown, status = 200): Promise<void> =>
    route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

  await page.route("**/*", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (!API_PATH.test(pathname)) return route.continue();

    const method = route.request().method();
    const [, rawId, leaf] = /^\/sessions\/([^/]+)(?:\/([a-z]+))?$/.exec(pathname) ?? [];
    const sessionId = rawId === undefined ? null : decodeURIComponent(rawId);

    if (pathname === "/auth/me") {
      const openMode = options.openMode ?? false;
      return json(route, {
        ok: true,
        authenticated,
        open_mode: openMode,
        auth_required: !authenticated && !openMode,
        username: authenticated ? "operator" : null,
        setup_required: setupRequired,
        // A signed-in scene has an account, so the settings dialog offers the
        // change form; the login scenes have none.
        password_login: passwordLogin,
      });
    }
    if (pathname === "/auth/login") return json(route, { ok: true, open_mode: false });
    if (pathname === "/auth/setup") {
      // First-run account creation: the server sets the session cookie and
      // every later probe reports the account that now exists.
      const body = (route.request().postDataJSON() ?? {}) as { username?: string };
      setupRequired = false;
      passwordLogin = true;
      authenticated = true;
      return json(route, { ok: true, username: body.username ?? "operator" }, 201);
    }
    if (pathname === "/auth/password") return json(route, { ok: true });
    if (pathname === "/auth/logout") return json(route, { ok: true });
    if (pathname === "/auth/session") return json(route, { ok: true, open_mode: false });
    // Readiness probe: the shell polls it on every screen, so it must never
    // depend on a live server (the header shows the LLM/Nextflow status).
    if (pathname === "/ready") {
      return json(route, { status: "ready", nextflow: "25.10", llm: "ok" });
    }
    if (pathname === "/inbox") {
      return json(route, { items: [], waiting: 0 });
    }
    // The pilot status carries the configured data roots; the welcome screen
    // and the settings facts read it (App.tsx, SettingsDialog.tsx). The default
    // deployment has none configured, which is what the welcome baseline shows.
    if (pathname === "/pilot") {
      return json(route, {
        mode: "pilot_single_user",
        actor: "operator",
        data_roots: DATA_ROOTS.slice(0, options.dataRoots ?? 0),
        preflight_qc: false,
        sandbox: { enabled: false, allow_shell: false, memory_mb: 0 },
      });
    }
    // The data picker (composer → "Данные на сервере") reads the roots, then
    // browses one of them. Two entries keep the tree renderable.
    if (pathname === "/data/roots") {
      const roots = DATA_ROOTS.slice(0, options.dataRoots ?? 0);
      return json(route, { roots, enabled: roots.length > 0 });
    }
    if (pathname === "/data/browse") {
      const params = new URL(route.request().url()).searchParams;
      const relative = params.get("path") ?? "";
      const root = params.get("root") ?? DATA_ROOTS[0]?.path ?? "/data";
      return json(route, {
        root,
        relative,
        path: relative ? `${root}/${relative}` : root,
        entries: relative
          ? [
              {
                name: "sample.fastq.gz",
                relative: `${relative}/sample.fastq.gz`,
                path: `${root}/${relative}/sample.fastq.gz`,
              },
            ]
          : [{ name: "rice", relative: "rice", path: `${root}/rice` }],
      });
    }
    // The cross-session stream (the HITL badge). One keep-alive frame: the
    // client reconnects with backoff, which is exactly what a quiet server does.
    if (pathname === "/events/global") {
      return route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        body: ": keep-alive\n\n",
      });
    }
    if (pathname.startsWith("/inbox/")) {
      // Dismiss/clear: the visual scenes never assert the count, only that the
      // request is part of the stubbed contract.
      return json(route, { dismissed: method === "POST" ? 1 : 0 });
    }
    if (pathname === "/export/all") {
      return route.fulfill({ status: 200, contentType: "application/zip", body: "" });
    }
    if (pathname === "/sessions") {
      if (method === "POST") return json(route, { session_id: DONE_ID });
      return json(route, {
        items: [...data.sessions, ...extra],
        total: data.sessions.length + extra.length,
        limit: 60,
        offset: 0,
      });
    }
    if (pathname === "/health") return json(route, { status: "ok" });
    // Self-update surface (plan 2026-11-13). The settings dialog reads the
    // running build on open and offers an explicit check; the fixtures are a
    // deployment without an updater, so no update button appears in a scene.
    if (pathname === "/system/version") {
      return json(route, {
        version: "0.1.0",
        commit: "0123456789abcdef",
        started_at: "2026-10-20T08:00:00Z",
        deploy: "docker",
      });
    }
    if (pathname === "/system/update") {
      if (method === "POST") {
        return json(route, { started: true, draining: true, active_sessions: 0 }, 202);
      }
      return json(route, {
        supported: false,
        available: null,
        image: null,
        current_digest: null,
        latest_digest: null,
        checked_at: null,
        reason: "not-configured",
        detail: null,
      });
    }
    if (pathname === "/system/update/status") {
      return json(route, {
        state: "idle",
        started_at: null,
        finished_at: null,
        detail: null,
        target_digest: null,
        previous_digest: null,
      });
    }
    if (pathname.startsWith("/settings/llm")) {
      // The settings dialog reads the provider on open; save/test answer with
      // the same view so the scene never depends on a provider being reachable.
      const view = {
        source: "Custom",
        model: "deepseek/deepseek-v4.1-flash",
        base_url: "https://api.example.com/v1",
        api_key_set: true,
        api_key_hint: "…9f1c",
        providers: [
          "Anthropic",
          "AzureOpenAI",
          "Bedrock",
          "Custom",
          "Gemini",
          "Groq",
          "Ollama",
          "OpenAI",
        ],
      };
      if (pathname.endsWith("/test")) return json(route, { ok: true, detail: "pong" });
      return json(route, view);
    }
    if (pathname === "/pipelines") return json(route, { entries: data.pipelines, errors: [] });
    if (pathname === "/uploads") {
      if (method === "DELETE") {
        return json(route, {
          deleted: new URL(route.request().url()).searchParams.get("name") ?? "",
        });
      }
      if (method === "POST") {
        return json(route, {
          name: "counts.csv",
          path: "/data/uploads/demo-done-0001/counts.csv",
          size: 2048,
          sha256: "0".repeat(64),
          kind: "table",
        });
      }
      return json(route, {
        session_id: new URL(route.request().url()).searchParams.get("session_id") ?? DONE_ID,
        root: "/data/uploads",
        files: UPLOADS,
      });
    }
    const uploadPreview = /^\/uploads\/([^/]+)\/([^/]+)\/preview$/.exec(pathname);
    if (uploadPreview) {
      const name = decodeURIComponent(uploadPreview[2] ?? "");
      return json(
        route,
        PREVIEWS[name] ?? {
          kind: "binary",
          name,
          size: 0,
          truncated: false,
          note: "нет превью",
        },
      );
    }
    if (pathname === "/skills") {
      return json(route, {
        skills: SKILLS,
        roots: { bundled: "/app/skills", user: "/home/loom/.loom/skills" },
      });
    }
    if (pathname.startsWith("/skills/")) {
      const name = decodeURIComponent(pathname.slice("/skills/".length));
      const skill = SKILLS.find((item) => item.name === name);
      if (!skill) return json(route, { detail: "skill not found" }, 404);
      return json(route, { ...skill, body: "# Когда применять\n\nТекст скилла." });
    }
    if (pathname === "/batches") return json(route, { items: data.batches });
    if (pathname === `/batch/${BATCH_ID}/items`) {
      return json(route, { batch_id: BATCH_ID, items: data.batchItems });
    }
    if (pathname === `/batch/${BATCH_ID}`) {
      return json(route, { batch_id: BATCH_ID, total: data.batchItems.length });
    }
    if (pathname === `/batch/${BATCH_ID}/cancel`) {
      return json(route, { batch_id: BATCH_ID, cancelled: 1 });
    }

    if (pathname === "/corpus/topics") return json(route, { topics: data.topics });
    if (pathname === "/corpus/promotions") {
      // The approval queue of the Explore session panel: no proposals in scenes.
      return json(route, { items: [] });
    }
    const corpus = /^\/corpus\/topics\/([^/]+)\/entities$/.exec(pathname);
    if (corpus) {
      const topicId = decodeURIComponent(corpus[1] ?? "");
      const kind = new URL(route.request().url()).searchParams.get("kind");
      const entities = (data.corpus[topicId] ?? []).filter(
        (entity) => !kind || entity.kind === kind,
      );
      return json(route, { topic_id: topicId, entities });
    }

    // Two-segment session routes the leaf regex below cannot see.
    if (pathname.endsWith("/goal/close")) return json(route, { phase: "complete" });
    if (pathname.endsWith("/report/research")) {
      return route.fulfill({ status: 200, contentType: "text/markdown", body: RESEARCH_REPORT });
    }

    if (sessionId && !summaryOf(sessionId, extra)) {
      unhandled.push(`${method} ${pathname} (unknown session)`);
      return json(route, { detail: "session not found" }, 404);
    }

    if (sessionId) {
      const journal = events(sessionId);
      switch (leaf) {
        case "journal":
          return json(route, {
            events: journal,
            last_seq: journal.at(-1)?.seq ?? 0,
            has_more: false,
          });
        case "state":
          // The cheap state poll is authoritative for the SPA: it reports the
          // scene's drive status, not the fixture's terminal row.
          return json(route, {
            session_id: sessionId,
            status: driveStatus ?? summaryOf(sessionId, extra)?.status ?? "done",
            updated_at: summaryOf(sessionId, extra)?.updated_at ?? null,
            last_seq: journal.at(-1)?.seq ?? 0,
            event_count: journal.length,
            pending: sessionId === WAIT_ID ? (pendingOverride ?? data.pending) : null,
            verdict: sessionId === WAIT_ID ? null : data.verdict,
          });
        case "events":
          return route.fulfill({
            status: 200,
            contentType: "text/event-stream",
            body: ": keep-alive\n\n",
          });
        case "report":
          return route.fulfill({ status: 200, contentType: "text/markdown", body: REPORT });
        case "cost":
          return json(route, data.cost);
        case "artifacts":
          return json(route, { items: artifacts(sessionId) });
        case "export":
          return route.fulfill({ status: 200, contentType: "application/zip", body: "" });
        case "verdict":
          return json(route, data.verdict);
        case "goal":
          return json(route, method === "POST" ? GOAL : sessionId === DONE_ID ? GOAL : null);
        case "todos":
          return json(route, sessionId === DONE_ID ? TODOS : { items: [] });
        case "skills":
          return json(route, {
            session_id: sessionId,
            skills: SKILLS.map((item) => ({
              ...item,
              effective_enabled: item.enabled,
              session_override: null,
            })),
          });
        case "task":
          return json(route, { status: "accepted" });
        case "cancel":
          return json(route, { session_id: sessionId, status: "cancelled" });
        case "messages":
          return json(route, { status: "accepted" });
        case "pause":
          driveStatus = "paused";
          return json(route, { status: "pausing" });
        case "resume":
          driveStatus = "running";
          return json(route, { status: "resumed" });
        case "steer":
          return json(route, { queued: true });
        case "rewind":
          driveStatus = "running";
          return json(route, { status: "running" });
        case "corpus": {
          // A session without a topic reads its own corpus (spec §4.2). The
          // fixtures only hold topic corpora, so the session view flattens them
          // and keeps the rows this session wrote.
          const kind = new URL(route.request().url()).searchParams.get("kind");
          const entities = Object.values(data.corpus)
            .flat()
            .filter((entity) => entity.session_id === sessionId && (!kind || entity.kind === kind));
          return json(route, { session_id: sessionId, entities });
        }
        case "facts":
          return json(route, {
            session_id: sessionId,
            facts:
              sessionId === EXPLORE_ID
                ? {
                    topic_id: "topic-1",
                    hitl_profile: "smart",
                    critic_review: { reviewed: true },
                  }
                : { hitl_profile: "smart" },
            // EXPLORE_NO_TOPIC_ID intentionally has no topic_id: its panes must
            // fall back to GET /sessions/{id}/corpus.
          });
        case "topic": {
          const body = (route.request().postDataJSON() ?? {}) as { topic_id?: string };
          return json(route, { session_id: sessionId, topic_id: body.topic_id ?? "topic-1" });
        }
        case "hitl": {
          // The toggle mid-session (spec §3.2): the server echoes the new fact.
          const body = (route.request().postDataJSON() ?? {}) as { profile?: string };
          return json(route, {
            agent_mode: summaryOf(sessionId, extra)?.agent_mode ?? "auto",
            hitl_profile: body.profile === "manual" ? "manual" : "smart",
          });
        }
        case "approve":
        case "reject":
          return json(route, { status: "ok" });
        case undefined:
          return json(route, detail(sessionId, driveStatus, extra));
        default:
          // The stub contract ("every API call must be stubbed"): an unknown
          // leaf is a fixture gap, so it is recorded and refused with a 404 —
          // never answered with a silent 200.
          unhandled.push(`${route.request().method()} ${pathname}`);
          return json(route, { detail: "not stubbed" }, 404);
      }
    }

    unhandled.push(`${route.request().method()} ${pathname}`);
    return json(route, { detail: "not stubbed" }, 404);
  });

  return { unhandled };
}
