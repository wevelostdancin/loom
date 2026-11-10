import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SessionDetail } from "../api/types";
import { EXPLORE_TAB_KEYS } from "../lib/mode";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function detail(
  id: string,
  status = "done",
  agentMode: SessionDetail["session"]["agent_mode"] = "auto",
): SessionDetail {
  return {
    session: {
      session_id: id,
      status: status as SessionDetail["session"]["status"],
      source: "web",
      batch_id: null,
      task_text: `task ${id}`,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      pending_type: null,
      has_report: false,
      mode: "explore",
      agent_mode: agentMode,
      actor: "tester",
      pipeline_name: null,
      data_dir: null,
      legal_hold: false,
    },
    analysis_yaml: null,
    pending: null,
    verdict: null,
    cost: null,
    artifacts: [],
    event_count: 0,
    last_seq: 0,
  };
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

/** Session summary as the list endpoint returns it. */
function summary(id: string) {
  return detail(id).session;
}

describe("nextPendingSeed", () => {
  const gate = { type: "plan", content: null, created_at: null };

  it("lets a new hitl_pending frame rebuild the gate", async () => {
    const { nextPendingSeed } = await import("./appStore");
    expect(nextPendingSeed(gate, "hitl_pending")).toBeUndefined();
  });

  it("clears a resolved gate when the graph moves on", async () => {
    const { nextPendingSeed } = await import("./appStore");
    for (const kind of ["stage", "agent_step", "done", "error"]) {
      expect(nextPendingSeed(gate, kind)).toBeNull();
    }
  });

  it("keeps the gate for frames that a paused graph can still emit", async () => {
    const { nextPendingSeed } = await import("./appStore");
    expect(nextPendingSeed(gate, "pipeline_progress")).toBe(gate);
    expect(nextPendingSeed(gate, "intervention")).toBe(gate);
    expect(nextPendingSeed(gate, "verdict")).toBe(gate);
  });
});

describe("openSession races", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("ignores a slow detail/journal response from the session the user left", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/sessions/A/journal")) {
          await sleep(40);
          return json({ events: [], last_seq: 0, has_more: false });
        }
        if (url.endsWith("/sessions/A")) {
          await sleep(40);
          return json(detail("A"));
        }
        if (url.includes("/sessions/B/journal")) {
          return json({ events: [], last_seq: 0, has_more: false });
        }
        return json(detail("B"));
      }),
    );

    void actions.openSession("A");
    await sleep(5);
    void actions.openSession("B");
    await sleep(120);

    expect(getState().currentId).toBe("B");
    expect(getState().current?.session.session_id).toBe("B");
    expect(getState().loadingSession).toBe(false);
  });

  it("exchanges a token from the URL fragment on boot and clears it", async () => {
    const { actions, getState } = await import("./appStore");
    const location = { hash: "#token=launch-token", pathname: "/", search: "" };
    const replaceState = vi.fn(() => {
      location.hash = "";
    });
    vi.stubGlobal("window", {
      location,
      history: { replaceState },
      addEventListener: vi.fn(),
    });
    const post = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url === "/auth/session") {
          post(JSON.parse(String(init?.body ?? "{}")));
          return json({ authenticated: true, open_mode: false, cookie: "loom_session" });
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.boot();

    expect(post).toHaveBeenCalledWith({ token: "launch-token" });
    expect(replaceState).toHaveBeenCalled();
    expect(location.hash).toBe("");
    expect(getState().auth?.authenticated).toBe(true);
    expect(getState().booted).toBe(true);
  });

  it("does not apply a detail refresh that lands after the session was closed", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/sessions/B")) {
          await sleep(40);
          return json(detail("B"));
        }
        return json(detail("A"));
      }),
    );

    await actions.openSession("B");
    expect(getState().currentId).toBe("B");

    const refresh = actions.refreshDetail();
    actions.resetSession();
    await refresh;
    await sleep(80);

    expect(getState().currentId).toBeNull();
    expect(getState().current).toBeNull();
  });
});

describe("password login", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("posts username, password and remember to /auth/login", async () => {
    const { actions, getState } = await import("./appStore");
    await actions.logout();
    const posted: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url === "/auth/login") {
          posted.push(JSON.parse(String(init?.body ?? "{}")));
          return json({ ok: true, open_mode: false });
        }
        if (url === "/auth/me") {
          return json({
            ok: true,
            authenticated: true,
            open_mode: false,
            auth_required: false,
            username: "alice",
          });
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    const ok = await actions.login({ username: "alice", password: "s3cret", remember: true });

    expect(ok).toBe(true);
    expect(posted).toEqual([{ username: "alice", password: "s3cret", remember: true }]);
    expect(getState().auth).toMatchObject({ authenticated: true, username: "alice" });
    expect(getState().authError).toBeNull();
  });

  it("answers a rejected password with one message that names no field", async () => {
    const { actions, getState } = await import("./appStore");
    await actions.logout();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (String(input) === "/auth/login") {
          return new Response(JSON.stringify({ detail: "invalid credentials" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    const ok = await actions.login({ username: "alice", password: "nope", remember: false });

    expect(ok).toBe(false);
    expect(getState().authError).toBe("Неверные имя пользователя или пароль");
    expect(getState().auth).toBeNull();
  });
});

describe("loopback open mode", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("starts the shell's background work in open mode too", async () => {
    const { shellUnlocked } = await import("./appStore");
    // App.tsx gates the global stream and the update check on this predicate.
    // A loopback dev server answers `authenticated: false, open_mode: true`
    // (spec §3.2), so gating on `authenticated` alone left the main dev path
    // with no update check and no stream at all.
    expect(
      shellUnlocked({
        ok: true,
        authenticated: false,
        open_mode: true,
        auth_required: false,
        username: null,
      }),
    ).toBe(true);
    // Both open-mode answers start the work, and so does a real session.
    expect(
      shellUnlocked({
        ok: true,
        authenticated: true,
        open_mode: true,
        auth_required: false,
        username: null,
      }),
    ).toBe(true);
    expect(
      shellUnlocked({
        ok: true,
        authenticated: true,
        open_mode: false,
        auth_required: false,
        username: "alice",
      }),
    ).toBe(true);
    // Behind the password card there is no shell to refresh yet.
    expect(shellUnlocked(null)).toBe(false);
    expect(
      shellUnlocked({
        ok: true,
        authenticated: false,
        open_mode: false,
        auth_required: true,
        username: null,
      }),
    ).toBe(false);
  });

  it("reads open_mode and auth_required instead of demanding a password", async () => {
    const { authMode } = await import("./appStore");
    expect(authMode(null)).toBe("password");
    expect(
      authMode({
        ok: true,
        authenticated: true,
        open_mode: false,
        auth_required: false,
        username: "alice",
      }),
    ).toBe("session");
    // A server may also answer `authenticated: true` in open mode: an existing
    // session wins, the card must not cover the shell.
    expect(
      authMode({
        ok: true,
        authenticated: true,
        open_mode: true,
        auth_required: false,
        username: null,
      }),
    ).toBe("session");
    expect(
      authMode({
        ok: true,
        authenticated: false,
        open_mode: true,
        auth_required: false,
        username: null,
      }),
    ).toBe("open");
    expect(
      authMode({
        ok: true,
        authenticated: false,
        open_mode: false,
        auth_required: true,
        username: null,
      }),
    ).toBe("password");
  });

  it("boots into the open-mode card without fetching the shell", async () => {
    const { actions, authMode, getState } = await import("./appStore");
    await actions.logout();
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        calls.push(String(input));
        if (String(input) === "/auth/me") {
          return json({
            ok: true,
            authenticated: false,
            open_mode: true,
            auth_required: false,
            username: null,
          });
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.boot();

    expect(getState().booted).toBe(true);
    expect(authMode(getState().auth)).toBe("open");
    expect(getState().auth?.authenticated).toBe(false);
    // Nothing but the probe: the shell must not load behind the card.
    expect(calls).toEqual(["/auth/me"]);
  });

  it("enters the shell without a reload or a password when the operator continues", async () => {
    const { actions, getState } = await import("./appStore");
    await actions.logout();
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        calls.push(String(input));
        if (String(input) === "/auth/me") {
          return json({
            ok: true,
            authenticated: false,
            open_mode: true,
            auth_required: false,
            username: null,
          });
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.boot();
    await actions.enterOpenMode();

    expect(getState().auth).toMatchObject({
      authenticated: true,
      open_mode: true,
      auth_required: false,
    });
    expect(calls.some((url) => url.startsWith("/sessions"))).toBe(true);
    expect(calls).not.toContain("/auth/login");
  });
});

describe("session list pagination", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("advances the server cursor even when a page repeats rows", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("offset=4")) {
          return json({ items: [summary("D")], total: 5, limit: 60, offset: 4 });
        }
        if (url.includes("offset=2")) {
          return json({ items: [summary("B"), summary("C")], total: 5, limit: 60, offset: 2 });
        }
        return json({ items: [summary("A"), summary("B")], total: 5, limit: 60, offset: 0 });
      }),
    );

    await actions.refreshSessions();
    await actions.loadMoreSessions();
    expect(getState().sessions.map((item) => item.session_id)).toEqual(["A", "B", "C"]);
    expect(getState().sessionsOffset).toBe(4);
    await actions.loadMoreSessions();
    expect(getState().sessions.map((item) => item.session_id)).toEqual(["A", "B", "C", "D"]);
    expect(getState().sessionsOffset).toBe(5);
  });

  it("drops a page that lands after the filter was refreshed", async () => {
    const { actions, getState } = await import("./appStore");
    let resolveMore: ((response: Response) => void) | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        if (String(input).includes("offset=")) {
          return new Promise<Response>((resolve) => {
            resolveMore = resolve;
          });
        }
        return Promise.resolve(
          json({ items: [summary("A"), summary("B")], total: 5, limit: 60, offset: 0 }),
        );
      }),
    );

    await actions.refreshSessions();
    const more = actions.loadMoreSessions();
    expect(resolveMore).toBeTypeOf("function");
    // A filter change rebases the list while the page request is in flight.
    actions.setStatusFilter("done");
    await sleep(20);
    resolveMore?.(json({ items: [summary("X"), summary("Y")], total: 5, limit: 60, offset: 2 }));
    await more;

    expect(getState().sessions.map((item) => item.session_id)).toEqual(["A", "B"]);
    expect(getState().sessionsOffset).toBe(2);
    expect(getState().sessionsLoadingMore).toBe(false);
  });
});

describe("terminal status frames", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("keeps a refused done frame distinct from done", async () => {
    const { actions, getState } = await import("./appStore");
    const encoder = new TextEncoder();
    let detailCalls = 0;
    let release = (): void => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    const frame = 'id: 2\nevent: done\ndata: {"status":"refused"}\n\n';
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(frame));
        controller.close();
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) {
          return new Response(body, {
            status: 200,
            headers: { "content-type": "text/event-stream" },
          });
        }
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/sessions/A")) {
          detailCalls += 1;
          // Hold the reconciliation fetch so the status under test is the one
          // derived from the live frame, not the one the server repeats later.
          if (detailCalls > 1) {
            await held;
            return json(detail("A", "refused"));
          }
          return json(detail("A", "running"));
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.openSession("A");
    const deadline = Date.now() + 1000;
    while (!getState().fold?.finished && Date.now() < deadline) await sleep(10);

    expect(getState().fold?.finished).toBe(true);
    expect(getState().current?.session.status).toBe("refused");

    release();
    await sleep(20);
    actions.resetSession();
  });
});

describe("HITL candidate names", () => {
  it("reads object candidates by name or pipeline, not only strings", async () => {
    const { candidates, firstCandidate } = await import("./appStore");
    const pending = {
      type: "pipeline_choice",
      content: {
        candidates: [
          { name: "rnaseq-de", confidence: 0.91 },
          { pipeline: "metabarcoding-16s", confidence: 0.4 },
        ],
      },
    } as unknown as Parameters<typeof firstCandidate>[0];

    expect(firstCandidate(pending)).toBe("rnaseq-de");
    expect(candidates(pending)).toEqual(["rnaseq-de", "metabarcoding-16s"]);
  });
});

describe("HITL approve body", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function withPending(type: string) {
    return {
      ...detail("A", "waiting_hitl"),
      pending: { type, content: { run_id: "run-1" }, created_at: null },
    };
  }

  it("sends the explicit accept body for a verified run without an exit code", async () => {
    const { actions } = await import("./appStore");
    let body: unknown = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/approve")) {
          body = JSON.parse(String(init?.body ?? "{}"));
          return json({ status: "running" });
        }
        return json(withPending("verified_without_exit_code"));
      }),
    );

    await actions.openSession("A");
    await actions.answerPending("approve", { content: { accept_unverified_exit: true } });

    // The accept route is explicit: the API refuses a bare approve.
    expect(body).toEqual({
      type: "verified_without_exit_code",
      content: { accept_unverified_exit: true },
    });
  });
});

describe("flow control (pause / steer / rewind)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  /** A closed empty SSE stream: the session has no live frames to deliver. */
  function sse(): Response {
    return new Response(new ReadableStream({ start: (c) => c.close() }), {
      status: 200,
      headers: { "content-type": "text/event-stream" },
    });
  }

  it("queues a steer message quietly and counts it", async () => {
    const { actions, getState } = await import("./appStore");
    let body: unknown = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/events")) return sse();
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.includes("/steer")) {
          body = JSON.parse(String(init?.body ?? "{}"));
          return json({ queued: true });
        }
        if (url.endsWith("/sessions/A")) return json(detail("A", "running"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    // This check is about the action: drop stray toasts from earlier tests.
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const sent = await actions.steerSession("считай только S1");

    expect(sent).toBe(true);
    expect(body).toEqual({ text: "считай только S1" });
    expect(getState().steerQueued).toBe(1);
    expect(getState().toasts).toEqual([]); // silent: the counter is the feedback
  });

  it("treats a queued follow-up as a steer, not a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) return sse();
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.includes("/messages")) return json({ status: "queued" });
        if (url.endsWith("/sessions/A")) return json(detail("A", "running"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const error = await actions.continueSession("A", "ещё уточнение");

    expect(error).toBeNull();
    expect(getState().steerQueued).toBe(1);
    expect(getState().toasts).toEqual([]);
  });

  it("resumes a paused drive and flips the local status", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) return sse();
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.includes("/resume")) return json({ status: "resumed" });
        if (url.endsWith("/sessions/A")) return json(detail("A", "paused"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    expect(getState().current?.session.status).toBe("paused");
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const resumed = await actions.resumeSession();

    expect(resumed).toBe(true);
    expect(getState().current?.session.status).toBe("running");
    expect(getState().toasts).toEqual([]);
  });

  it("pauses until the durable status says the drive stopped", async () => {
    const { actions, getState } = await import("./appStore");
    let pauseCalls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) return sse();
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.includes("/pause")) {
          pauseCalls += 1;
          return json({ status: pauseCalls === 1 ? "pausing" : "paused" });
        }
        if (url.endsWith("/sessions/A")) return json(detail("A", "paused"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    for (const item of getState().toasts) actions.dismissToast(item.id);

    await actions.pauseSession();

    expect(getState().current?.session.status).toBe("paused");
    expect(getState().toasts).toEqual([]);
  });
});

describe("goal bar (появление / исчезновение)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const goal = {
    id: "goal-1",
    objective: "Собрать rnaseq-отчёт",
    phase: "active",
    rounds: 1,
    max_rounds: 32,
  };

  function error(body: unknown, status = 400): Response {
    return new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json" },
    });
  }

  it("shows the bar when the session has an active goal and hides it after close", async () => {
    const { actions, getState } = await import("./appStore");
    let closeMethod: string | null = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal/close")) {
          closeMethod = init?.method ?? null;
          return json({ phase: "complete" });
        }
        if (url.endsWith("/goal")) return json(goal);
        if (url.endsWith("/todos")) return json({ items: [] });
        return json(detail("A"));
      }),
    );

    await actions.openSession("A");
    // The bar exists only while the goal is active.
    expect(getState().goal).toEqual(goal);

    const failure = await actions.closeGoal();

    expect(failure).toBeNull();
    expect(closeMethod).toBe("POST");
    // Закрыть цель removes the bar.
    expect(getState().goal).toBeNull();
  });

  it("keeps the bar hidden when the session has no goal", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        return json(detail("A"));
      }),
    );

    await actions.openSession("A");

    expect(getState().goal).toBeNull();
  });

  it("sets a new goal from the bar and shows it", async () => {
    const { actions, getState } = await import("./appStore");
    let body: unknown = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal") && method === "POST") {
          body = JSON.parse(String(init?.body ?? "{}"));
          return json({ ...goal, objective: "новая цель" });
        }
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        return json(detail("A"));
      }),
    );
    await actions.openSession("A");

    const failure = await actions.setGoal("новая цель");

    expect(failure).toBeNull();
    expect(body).toEqual({ objective: "новая цель" });
    expect(getState().goal?.objective).toBe("новая цель");
  });

  it("reports a rejected goal mutation inline instead of a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal") && method === "POST") {
          return error({ detail: "цель уже закрыта" });
        }
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        return json(detail("A"));
      }),
    );
    await actions.openSession("A");
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const message = await actions.setGoal("новая цель");

    expect(message).toContain("цель уже закрыта");
    expect(getState().toasts).toEqual([]);
    expect(getState().goal).toBeNull();
  });
});

describe("schedules CRUD (мок-клиент)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const list = [
    {
      id: "sch-1",
      kind: "every",
      at: null,
      every_minutes: 30,
      task_text: "проверить входящие FASTQ",
      next_run_at: "2026-11-07T18:00:00Z",
      created_at: "2026-11-07T09:00:00Z",
    },
    {
      id: "sch-2",
      kind: "at",
      at: "2026-11-08T09:30:00Z",
      every_minutes: null,
      task_text: "утренний обзор результатов",
      next_run_at: "2026-11-08T09:30:00Z",
      created_at: "2026-11-07T09:00:00Z",
    },
  ];

  it("loads the schedule list from the items envelope", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ items: list })),
    );
    await actions.refreshSchedules();
    expect(getState().schedules.map((item) => item.id)).toEqual(["sch-1", "sch-2"]);
  });

  it("creates a schedule and refreshes the list", async () => {
    const { actions, getState } = await import("./appStore");
    let body: unknown = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        if ((init?.method ?? "GET") === "POST") {
          body = JSON.parse(String(init?.body ?? "{}"));
          return json(list[0]);
        }
        void input;
        return json({ items: list });
      }),
    );

    const failure = await actions.createSchedule({
      kind: "every",
      every_minutes: 15,
      task_text: "проверить входящие FASTQ",
    });

    expect(failure).toBeNull();
    expect(body).toEqual({
      kind: "every",
      every_minutes: 15,
      task_text: "проверить входящие FASTQ",
    });
    expect(getState().schedules.map((item) => item.id)).toEqual(["sch-1", "sch-2"]);
  });

  it("deletes a schedule and drops it from the list", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if ((init?.method ?? "GET") === "DELETE") {
          expect(url).toBe("/schedules/sch-1");
          return json({ ok: true });
        }
        return json({ items: list });
      }),
    );
    await actions.refreshSchedules();

    const failure = await actions.deleteSchedule("sch-1");

    expect(failure).toBeNull();
    expect(getState().schedules.map((item) => item.id)).toEqual(["sch-2"]);
  });

  it("reports a rejected create inline instead of a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        if ((init?.method ?? "GET") === "POST") {
          void input;
          return new Response(JSON.stringify({ detail: "интервал вне допуска" }), {
            status: 400,
            headers: { "content-type": "application/json" },
          });
        }
        return json({ items: list });
      }),
    );
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const message = await actions.createSchedule({
      kind: "every",
      every_minutes: 0,
      task_text: "проверить",
    });

    expect(message).toContain("интервал вне допуска");
    expect(getState().toasts).toEqual([]);
  });
});

describe("inline feedback instead of toasts (ui-brief §5)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function sse(): Response {
    return new Response(new ReadableStream({ start: (c) => c.close() }), {
      status: 200,
      headers: { "content-type": "text/event-stream" },
    });
  }

  function httpError(detail: string, status = 400): Response {
    return new Response(JSON.stringify({ detail }), {
      status,
      headers: { "content-type": "application/json" },
    });
  }

  it("sendTask opens the created session without a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url === "/sessions" && method === "POST") return json({ session_id: "A" });
        if (url.endsWith("/sessions/A/task")) return json({ status: "accepted" });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/A")) return json(detail("A"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const error = await actions.sendTask({ taskText: "проанализируй" });

    expect(error).toBeNull();
    expect(getState().toasts).toEqual([]); // the opened session is the feedback
    expect(getState().currentId).toBe("A");
  });

  it("sendTask reports inline and compensates the orphaned pending session", async () => {
    const { actions, getState } = await import("./appStore");
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        calls.push(`${method} ${url}`);
        if (url === "/sessions" && method === "POST") return json({ session_id: "A" });
        if (url.endsWith("/sessions/A/task")) return httpError("нет входных данных");
        if (url.endsWith("/sessions/A/cancel"))
          return json({ session_id: "A", status: "cancelled" });
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    for (const item of getState().toasts) actions.dismissToast(item.id);
    actions.resetSession();

    const error = await actions.sendTask({ taskText: "проанализируй" });

    expect(error).toContain("нет входных данных");
    expect(getState().toasts).toEqual([]);
    // M6: the created-but-never-started session is compensated, not left pending.
    expect(calls).toContain("POST /sessions/A/cancel");
    expect(getState().currentId).toBeNull();
  });

  it("a follow-up on a finished session lands in the transcript without a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) return sse();
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.includes("/messages")) return json({ status: "accepted" });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/A")) return json(detail("A"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const error = await actions.continueSession("A", "продолжим отчёт");

    expect(error).toBeNull();
    expect(getState().toasts).toEqual([]);
  });

  it("a rejected follow-up reports inline instead of a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/messages")) return httpError("сессия не готова");
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const error = await actions.continueSession("A", "продолжим");

    expect(error).toContain("сессия не готова");
    expect(getState().toasts).toEqual([]);
  });

  it("stopSession refreshes the status without a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) return sse();
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.includes("/cancel")) return json({ session_id: "A", status: "cancelled" });
        if (url.endsWith("/inbox")) return json({ items: [] });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/A")) return json(detail("A", "running"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const error = await actions.stopSession();

    expect(error).toBeNull();
    expect(getState().toasts).toEqual([]); // the status chip is the feedback
  });

  it("startDemo opens the demo session without a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        if (url === "/demo" && method === "POST") return json({ session_id: "A" });
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/A")) return json(detail("A"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const error = await actions.startDemo();

    expect(error).toBeNull();
    expect(getState().toasts).toEqual([]);
    expect(getState().currentId).toBe("A");
  });

  it("batchCreate returns the created batch inline instead of a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url === "/batch" && (init?.method ?? "GET") === "POST") {
          return json({ batch_id: "b1", session_ids: ["s1", "s2"] });
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const result = await actions.batchCreate("analysis_yaml: a\n---\nanalysis_yaml: b");

    expect(result).toEqual({ batchId: "b1", error: null });
    expect(getState().toasts).toEqual([]);
  });

  it("batchCreate reports a rejected create inline instead of a toast", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url === "/batch" && (init?.method ?? "GET") === "POST") {
          return httpError("пайплайн не найден");
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    for (const item of getState().toasts) actions.dismissToast(item.id);

    const result = await actions.batchCreate("analysis_yaml: a");

    expect(result.batchId).toBeNull();
    expect(result.error).toContain("пайплайн не найден");
    expect(getState().toasts).toEqual([]);
  });
});

describe("steer queue counter resets (M5)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("a finished background job is not a step boundary", async () => {
    const { actions, getState } = await import("./appStore");
    const encoder = new TextEncoder();
    const held: { controller?: ReadableStreamDefaultController<Uint8Array> } = {};
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        held.controller = c;
      },
    });
    const frame = (id: number, data: Record<string, unknown>) =>
      `id: ${id}\nevent: agent_step\ndata: ${JSON.stringify(data)}\n\n`;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) {
          return new Response(body, {
            status: 200,
            headers: { "content-type": "text/event-stream" },
          });
        }
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.includes("/steer")) return json({ queued: true });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/A")) return json(detail("A", "running"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    await actions.steerSession("считай только S1");
    expect(getState().steerQueued).toBe(1);

    held.controller?.enqueue(encoder.encode(frame(5, { action: "job_done", tool: "bash" })));
    await sleep(30);

    // A job closing is not a step boundary: the queue still counts.
    expect(getState().steerQueued).toBe(1);

    held.controller?.enqueue(
      encoder.encode(frame(6, { action: "write_file", tool: "write_file" })),
    );
    await sleep(30);

    // A real step passed its boundary: the queue drained before that call.
    expect(getState().steerQueued).toBe(0);
    held.controller?.close();
  });
});

describe("update banner", () => {
  /** The store touches `window` for the route and, on success, for the reload. */
  function stubWindow() {
    const location = { hash: "", pathname: "/", search: "", reload: vi.fn() };
    vi.stubGlobal("window", {
      location,
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
    return location;
  }

  beforeEach(stubWindow);

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("records an available update from /system/update-check", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        json({
          update_available: true,
          behind_count: 3,
          remote_date: "2026-11-08",
          ui_update_supported: true,
        }),
      ),
    );

    await actions.refreshUpdateCheck();

    expect(getState().update).toMatchObject({
      available: true,
      behindCount: 3,
      remoteDate: "2026-11-08",
      uiSupported: true,
    });
  });

  it("hides the banner when the server has no update endpoint", async () => {
    const { actions, getState } = await import("./appStore");
    // The store is module state: start this case from a signed-out snapshot so
    // a banner left by an earlier case cannot make the assertion pass by luck.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 })),
    );
    await actions.logout();

    await actions.refreshUpdateCheck();

    expect(getState().update.available).toBe(false);
    expect(getState().update.error).toBeNull();
  });

  it("keeps the step log and the server error when the update fails", async () => {
    const { actions, getState } = await import("./appStore");
    const fetchMock = vi.fn(async (input: string) => {
      if (String(input).endsWith("/system/update")) {
        return json({
          ok: false,
          steps: [{ name: "preflight", ok: false, log: "рабочее дерево изменено" }],
          error: "Рабочее дерево изменено: обновите вручную.",
        });
      }
      return json({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await actions.startUpdate();

    const { update } = getState();
    expect(update.running).toBe(false);
    expect(update.restarting).toBe(false);
    expect(update.steps).toEqual([
      { name: "preflight", ok: false, log: "рабочее дерево изменено" },
    ]);
    expect(update.error).toBe("Рабочее дерево изменено: обновите вручную.");
    // A failed update must not probe the server or reload the page.
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith("/health"))).toBe(false);
  });

  it("waits for /health after a successful update and reloads the page", async () => {
    const { actions, getState } = await import("./appStore");
    const location = stubWindow();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.endsWith("/system/update")) {
          return json({
            ok: true,
            steps: [{ name: "pull", ok: true, log: "fast-forward" }],
            error: null,
          });
        }
        if (url.endsWith("/health")) return json({ status: "ok" });
        return json({});
      }),
    );

    await actions.startUpdate();

    expect(getState().update.restarting).toBe(true);
    expect(getState().update.error).toBeNull();
    expect(location.reload).toHaveBeenCalledTimes(1);
  });
});

describe("hitl toggle (spec §3.2)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  /** Answer everything openSession touches for one terminal session. */
  function sessionStubs(id: string, calls: { method: string; url: string; body: string }[]) {
    return vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({ method, url, body: String(init?.body ?? "") });
      if (url.endsWith(`/sessions/${id}/hitl`)) {
        const body = JSON.parse(String(init?.body ?? "{}")) as { profile: string };
        return json({ agent_mode: "auto", hitl_profile: body.profile });
      }
      if (url.includes(`/sessions/${id}/journal`)) {
        return json({ events: [], last_seq: 0, has_more: false });
      }
      if (url.endsWith(`/sessions/${id}/goal`)) return json(null);
      if (url.endsWith(`/sessions/${id}/todos`)) return json({ items: [] });
      if (url.endsWith(`/sessions/${id}`)) return json(detail(id));
      if (url === "/sessions") return json({ session_id: id });
      if (url.endsWith("/task")) return json({ status: "accepted" });
      if (url === "/inbox") return json({ items: [], waiting: 0, overdue: 0 });
      return json({ items: [], total: 0, limit: 60, offset: 0 });
    });
  }

  it("patches the profile of the open session and keeps the server's answer", async () => {
    const { actions, getState } = await import("./appStore");
    const calls: { method: string; url: string; body: string }[] = [];
    vi.stubGlobal("fetch", sessionStubs("H1", calls));

    await actions.openSession("H1");
    expect(await actions.setHitlProfile("manual")).toBeNull();

    const patch = calls.find((call) => call.method === "PATCH");
    expect(patch?.url).toBe("/sessions/H1/hitl");
    expect(JSON.parse(patch?.body ?? "{}")).toEqual({ profile: "manual" });
    expect(getState().current?.session.hitl_profile).toBe("manual");
  });

  it("writes the manual profile with the hitl route, not as a mode", async () => {
    const { actions } = await import("./appStore");
    const calls: { method: string; url: string; body: string }[] = [];
    vi.stubGlobal("fetch", sessionStubs("H2", calls));

    await actions.sendTask({ taskText: "посчитать", hitlProfile: "manual" });

    const created = calls.find((call) => call.method === "POST" && call.url === "/sessions");
    const submitted = calls.find((call) => call.url.endsWith("/sessions/H2/task"));
    expect(JSON.parse(created?.body ?? "{}")).toMatchObject({ agent_mode: "auto" });
    expect(JSON.parse(submitted?.body ?? "{}")).toMatchObject({ agent_mode: "auto" });
    const patch = calls.find((call) => call.method === "PATCH");
    expect(patch?.url).toBe("/sessions/H2/hitl");
    expect(JSON.parse(patch?.body ?? "{}")).toEqual({ profile: "manual" });
  });

  it("keeps smart as plain auto and leaves an Explore session alone", async () => {
    const { actions } = await import("./appStore");
    const calls: { method: string; url: string; body: string }[] = [];
    vi.stubGlobal("fetch", sessionStubs("H3", calls));

    await actions.sendTask({ taskText: "посчитать", hitlProfile: "smart" });
    const smart = calls.find((call) => call.method === "POST" && call.url === "/sessions");
    expect(JSON.parse(smart?.body ?? "{}")).toMatchObject({ agent_mode: "auto" });

    calls.length = 0;
    await actions.sendTask({
      taskText: "исследовать",
      agentMode: "explore",
      hitlProfile: "manual",
    });
    const explore = calls.find((call) => call.method === "POST" && call.url === "/sessions");
    expect(JSON.parse(explore?.body ?? "{}")).toMatchObject({ agent_mode: "explore" });
  });
});

describe("explore routing and topics (spec §4.1)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("opens the corpus tab from a deep link", async () => {
    const { actions, getState } = await import("./appStore");
    const location = { hash: "#/s/EX1/corpus", pathname: "/", search: "" };
    vi.stubGlobal("window", {
      location,
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url === "/auth/me") {
          return json({
            ok: true,
            authenticated: true,
            open_mode: false,
            auth_required: false,
            username: "operator",
          });
        }
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/EX1")) return json(detail("EX1"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.boot();

    expect(getState().currentId).toBe("EX1");
    expect(getState().tab).toBe("corpus");
  });

  it("attaches a new explore session to the chosen topic", async () => {
    const { actions } = await import("./appStore");
    const posted: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (init?.method === "POST") posted.push({ url, body: JSON.parse(String(init.body)) });
        if (url.endsWith("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url === "/sessions") return json({ session_id: "EX2" });
        if (url.endsWith("/sessions/EX2")) return json(detail("EX2"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.sendTask({
      taskText: "найти статьи",
      agentMode: "explore",
      topicId: "topic-1",
    });

    const attach = posted.find((call) => call.url === "/sessions/EX2/topic");
    expect(attach?.body).toEqual({ topic_id: "topic-1" });
  });
});

describe("explore session panes (spec §4.2)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  /** Answer everything openSession touches for one terminal Explore session. */
  function exploreStubs(id: string) {
    return vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes(`/sessions/${id}/journal`))
        return json({ events: [], last_seq: 0, has_more: false });
      if (url.endsWith(`/sessions/${id}/goal`)) return json(null);
      if (url.endsWith(`/sessions/${id}/todos`)) return json({ items: [] });
      if (url.endsWith(`/sessions/${id}`)) return json(detail(id, "done", "explore"));
      return json({ items: [], total: 0, limit: 60, offset: 0 });
    });
  }

  it("opens the transcript when the carried tab is not an Explore pane", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal("fetch", exploreStubs("EX10"));
    // The user left an Auto analysis on its tokens view; an Explore session has
    // no such pane, so the carried tab must not open an empty panel.
    await actions.setTab("cost");
    expect(getState().tab).toBe("cost");

    await actions.openSession("EX10");

    expect(getState().tab).toBe("transcript");
    expect(getState().current?.session.agent_mode).toBe("explore");
  });

  it("keeps every pane the Explore session offers", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal("fetch", exploreStubs("EX11"));

    for (const tab of EXPLORE_TAB_KEYS) {
      await actions.openSession("EX11", { tab });
      expect(getState().tab).toBe(tab);
    }
  });

  it("keeps the tokens view for an Auto session", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/EX12")) return json(detail("EX12"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.openSession("EX12", { tab: "cost" });

    expect(getState().tab).toBe("cost");
  });

  it("maps a foreign tab requested while the Explore session is open", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal("fetch", exploreStubs("EX13"));
    await actions.openSession("EX13", { tab: "corpus" });

    // The palette and a pasted hash can still ask for the Auto cost view.
    await actions.setTab("cost");

    expect(getState().tab).toBe("transcript");
  });
});
