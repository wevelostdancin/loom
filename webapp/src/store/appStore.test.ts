import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { InboxItem, SessionDetail } from "../api/types";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function detail(id: string, status = "done"): SessionDetail {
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
      actor: "tester",
      pipeline_name: null,
      data_dir: null,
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
    // A settled message, a tool launch and a warning are progress too: a gate
    // that was resolved elsewhere must not leave its card behind them.
    for (const kind of [
      "stage",
      "agent_step",
      "done",
      "error",
      "assistant",
      "tool_started",
      "warning",
      "hitl_resolved",
    ]) {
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
      type: "manual_review",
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

  it("refetches the goal once when the drive reaches its terminal close", async () => {
    const { actions, getState } = await import("./appStore");
    const encoder = new TextEncoder();
    const frame = 'id: 2\nevent: done\ndata: {"status":"done"}\n\n';
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(frame));
        controller.close();
      },
    });
    let goalCalls = 0;
    let detailCalls = 0;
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
        if (url.endsWith("/goal")) {
          goalCalls += 1;
          return json({ ...goal, rounds: goalCalls });
        }
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/state")) {
          return json({ session_id: "A", status: "done", last_seq: 2, event_count: 1 });
        }
        if (url.endsWith("/sessions/A")) {
          detailCalls += 1;
          return json(detail("A", detailCalls === 1 ? "running" : "done"));
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.openSession("A");
    // The snapshot taken when the session opened still shows the old round.
    expect(getState().goal?.rounds).toBe(1);

    const deadline = Date.now() + 1000;
    while (getState().goal?.rounds !== 2 && Date.now() < deadline) await sleep(10);

    // One request at open, one at the terminal close — never one per frame.
    expect(goalCalls).toBe(2);
    expect(getState().goal?.rounds).toBe(2);
    await sleep(20);
    expect(goalCalls).toBe(2);
    actions.resetSession();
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

  it("refetches the snapshot when the server announces a journal gap", async () => {
    const { actions, getState } = await import("./appStore");
    const encoder = new TextEncoder();
    const held: { controller?: ReadableStreamDefaultController<Uint8Array> } = {};
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        held.controller = c;
      },
    });
    let details = 0;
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
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/A")) {
          details += 1;
          return json(detail("A", "running"));
        }
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    expect(details).toBe(1);
    const toasts = getState().toasts.length;

    // The synthetic frame carries the client's own cursor as its seq, so a
    // dedupe by seq would swallow it: the gap must still be acted on.
    held.controller?.enqueue(
      encoder.encode(
        'id: 0\nevent: replay_gap\ndata: {"from_seq":0,"earliest_seq":40,"epoch":"bus-b"}\n\n',
      ),
    );
    await sleep(30);

    expect(details, "the snapshot is refetched").toBe(2);
    expect(getState().toasts.length, "the operator is told").toBe(toasts + 1);
    // It is not a run frame: the status must not be rewritten by it.
    expect(getState().current?.session.status).toBe("running");
    held.controller?.close();
  });
});

describe("answer draft retention (live turn)", () => {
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

  /** A live session stream the test pushes frames into, plus the open store. */
  async function liveSession(journal: unknown[] = []) {
    const { actions } = await import("./appStore");
    const { getDraft, resetDraft } = await import("../lib/draft");
    resetDraft();
    const encoder = new TextEncoder();
    const held: { controller?: ReadableStreamDefaultController<Uint8Array> } = {};
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        held.controller = c;
      },
    });
    const send = (seq: number, kind: string, data: Record<string, unknown>): void =>
      held.controller?.enqueue(
        encoder.encode(
          "id: " + seq + "\nevent: " + kind + "\ndata: " + JSON.stringify(data) + "\n\n",
        ),
      );
    const lastSeq = journal.length > 0 ? (journal.at(-1) as { seq: number }).seq : 0;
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
        if (url.includes("/journal")) {
          return json({ events: journal, last_seq: lastSeq, has_more: false });
        }
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/sessions/A")) return json(detail("A", "running"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );
    await actions.openSession("A");
    const close = (): void => {
      held.controller?.close();
      actions.resetSession();
    };
    return { actions, getDraft, send, close };
  }

  it("keeps the draft through a tool call and ignores deltas after the answer", async () => {
    const { getDraft, send, close } = await liveSession();
    send(1, "answer_delta", { text_delta: "Сначала " });
    await sleep(80);
    expect(getDraft()).toBe("Сначала ");

    // A tool call starting is not the end of the answer: the words stay.
    send(2, "tool_started", { call_id: "c1", tool: "bash" });
    await sleep(40);
    expect(getDraft()).toBe("Сначала ");

    // The settled assistant message replaces the draft.
    send(3, "assistant", { text: "Сначала посмотрю" });
    await sleep(40);
    expect(getDraft()).toBe("");

    // A late coalesced chunk of the settled turn (lower seq) is ignored.
    send(1, "answer_delta", { text_delta: "хвост" });
    await sleep(80);
    expect(getDraft()).toBe("");

    close();
  });

  it("renders every chunk of a burst that shares one seq", async () => {
    // All chunks of one answer carry the seq of the last durable event: a
    // "strictly newer" guard would show only the first and freeze the text.
    const { getDraft, send, close } = await liveSession();
    for (const text of ["Про", "филь ", "сработал"]) send(1, "answer_delta", { text_delta: text });
    await sleep(80);
    expect(getDraft()).toBe("Профиль сработал");
    close();
  });

  it("starts the draft from the first chunk when the session opens mid-answer", async () => {
    // The journal ends at the step before the answer: nothing streamed on
    // this connection yet, and the first chunk has to open the draft.
    const step = {
      seq: 7,
      kind: "agent_step",
      payload: { node: "bash", tool: "bash", action: "bash", outcome: "ok" },
      created_at: "2026-01-01T00:00:00Z",
    };
    const { getDraft, send, close } = await liveSession([step]);
    send(7, "answer_delta", { text_delta: "Смотрю " });
    send(7, "answer_delta", { text_delta: "данные" });
    await sleep(80);
    expect(getDraft()).toBe("Смотрю данные");
    close();
  });

  it("drops a tail that arrives after the answer settled and starts the next one", async () => {
    const { getDraft, send, close } = await liveSession();
    send(1, "answer_delta", { text_delta: "готово" });
    await sleep(40);
    send(2, "agent_step", { action: "final", final: "готово" });
    await sleep(40);
    expect(getDraft()).toBe("");

    // The settle is the last durable event: a chunk with the same seq is the
    // tail of the answer that just settled, never a ghost of it.
    send(2, "answer_delta", { text_delta: " хвост" });
    await sleep(80);
    expect(getDraft()).toBe("");

    // A durable frame moves the seq, so the next answer starts a new draft.
    send(3, "user_message", { text: "ещё" });
    send(3, "answer_delta", { text_delta: "второй ответ" });
    await sleep(80);
    expect(getDraft()).toBe("второй ответ");
    close();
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
        return json({ hitl_profile: body.profile });
      }
      if (url.includes(`/sessions/${id}/journal`)) {
        return json({ events: [], last_seq: 0, has_more: false });
      }
      if (url.endsWith(`/sessions/${id}/goal`)) return json(null);
      if (url.endsWith(`/sessions/${id}/todos`)) return json({ items: [] });
      if (url.endsWith(`/sessions/${id}`)) return json(detail(id));
      if (url === "/sessions") return json({ session_id: id });
      if (url.endsWith("/task")) return json({ status: "accepted" });
      if (url === "/inbox") return json({ items: [], waiting: 0 });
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
    expect(JSON.parse(created?.body ?? "{}")).not.toHaveProperty("agent_mode");
    expect(JSON.parse(submitted?.body ?? "{}")).not.toHaveProperty("agent_mode");
    const patch = calls.find((call) => call.method === "PATCH");
    expect(patch?.url).toBe("/sessions/H2/hitl");
    expect(JSON.parse(patch?.body ?? "{}")).toEqual({ profile: "manual" });
  });

  it("sends no PATCH for the smart default", async () => {
    const { actions } = await import("./appStore");
    const calls: { method: string; url: string; body: string }[] = [];
    vi.stubGlobal("fetch", sessionStubs("H3", calls));

    await actions.sendTask({ taskText: "посчитать", hitlProfile: "smart" });

    expect(calls.find((call) => call.method === "PATCH")).toBeUndefined();
  });
});

describe("gate status and lifecycle (C1)", () => {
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

  /** An SSE body the test feeds frame by frame. */
  function liveStream(): {
    body: ReadableStream<Uint8Array>;
    push: (id: number, kind: string, payload: Record<string, unknown>) => void;
  } {
    const encoder = new TextEncoder();
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const body = new ReadableStream<Uint8Array>({
      start(next) {
        controller = next;
      },
    });
    return {
      body,
      push: (id, kind, payload) => {
        controller?.enqueue(
          encoder.encode(`id: ${id}\nevent: ${kind}\ndata: ${JSON.stringify(payload)}\n\n`),
        );
      },
    };
  }

  async function until(predicate: () => boolean): Promise<void> {
    const deadline = Date.now() + 1000;
    while (!predicate() && Date.now() < deadline) await sleep(10);
  }

  it("keeps an explicit no-gate decision for every frame", async () => {
    const { nextPendingSeed } = await import("./appStore");
    for (const kind of [
      "pipeline_progress",
      "intervention",
      "verdict",
      "assistant",
      "tool_started",
      "warning",
      "hitl_resolved",
      "stage",
      "agent_step",
    ]) {
      expect(nextPendingSeed(null, kind)).toBeNull();
    }
  });

  it("returns the session to running after the gate is resolved", async () => {
    const { actions, getState } = await import("./appStore");
    const stream = liveStream();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events")) {
          return new Response(stream.body, {
            status: 200,
            headers: { "content-type": "text/event-stream" },
          });
        }
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/state")) {
          return json({ session_id: "A", status: "running", last_seq: 0, event_count: 0 });
        }
        if (url.endsWith("/sessions/A")) return json(detail("A", "running"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.openSession("A");
    stream.push(1, "hitl_pending", { type: "manual_review" });
    await until(() => getState().current?.session.status === "waiting_hitl");
    expect(getState().fold?.pending?.type).toBe("manual_review");

    stream.push(2, "hitl_resolved", { decision: "approve" });
    await until(() => getState().current?.session.status === "running");
    expect(getState().current?.session.status).toBe("running");
    expect(getState().fold?.pending).toBeNull();

    // A warning is progress too: it must not leave the card behind.
    stream.push(3, "hitl_pending", { type: "qc_gate" });
    await until(() => getState().fold?.pending?.type === "qc_gate");
    stream.push(4, "warning", { code: "lost_exit_code" });
    await until(() => getState().fold?.pending === null);
    expect(getState().fold?.pending).toBeNull();
    expect(getState().current?.session.status).toBe("running");
    actions.resetSession();
  });

  it("takes the status from the state endpoint", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/state")) {
          return json({
            session_id: "A",
            status: "running",
            last_seq: 0,
            event_count: 0,
            pending: null,
          });
        }
        return json(detail("A", "waiting_hitl"));
      }),
    );

    await actions.openSession("A");
    await actions.refreshState();

    expect(getState().current?.session.status).toBe("running");
    actions.resetSession();
  });

  it("follows a done session that has an active goal", async () => {
    const { actions, getState } = await import("./appStore");
    const stream = liveStream();
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        calls.push(url);
        if (url.includes("/events")) {
          return new Response(stream.body, {
            status: 200,
            headers: { "content-type": "text/event-stream" },
          });
        }
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) {
          return json({ id: "g", objective: "цель", phase: "active", rounds: 1, max_rounds: 8 });
        }
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/state")) {
          return json({ session_id: "A", status: "done", last_seq: 0, event_count: 0 });
        }
        return json(detail("A", "done"));
      }),
    );

    await actions.openSession("A");
    await until(() => getState().connected);

    expect(calls.some((url) => url.includes("/events"))).toBe(true);
    actions.resetSession();
  });

  it("verifies a done snapshot against the state endpoint before going quiet", async () => {
    const { actions, getState } = await import("./appStore");
    const stream = liveStream();
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        calls.push(url);
        if (url.includes("/events")) {
          return new Response(stream.body, {
            status: 200,
            headers: { "content-type": "text/event-stream" },
          });
        }
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (url.endsWith("/state")) {
          return json({ session_id: "A", status: "running", last_seq: 0, event_count: 0 });
        }
        return json(detail("A", "done"));
      }),
    );

    await actions.openSession("A");
    await until(() => getState().connected);

    expect(getState().current?.session.status).toBe("running");
    expect(calls.some((url) => url.includes("/events"))).toBe(true);
    actions.resetSession();
  });
});

describe("inbox refresh and optimistic dismiss (C1-7)", () => {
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

  function notice(id: number, sessionId = `S${id}`): InboxItem {
    return {
      session_id: sessionId,
      status: "done",
      mode: "explore",
      task_text: `task ${id}`,
      actor: null,
      pending_type: null,
      notification_id: id,
      interaction_type: null,
      content: null,
      waiting_since: null,
      age_hours: 0,
    };
  }

  const ids = (items: InboxItem[]) => items.map((item) => item.notification_id ?? item.session_id);

  it("drops a stale inbox response that lands after a dismiss", async () => {
    const { actions, getState } = await import("./appStore");
    const pending: { release?: (response: Response) => void } = {};
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        const url = String(input);
        if (url.endsWith("/inbox")) {
          calls += 1;
          if (calls === 1) {
            return Promise.resolve(json({ items: [notice(1), notice(2)], waiting: 0 }));
          }
          if (calls === 2) {
            // The slow, stale read: it started before the dismiss.
            return new Promise<Response>((resolve) => {
              pending.release = resolve;
            });
          }
          return Promise.resolve(json({ items: [notice(2)], waiting: 0 }));
        }
        if (url.includes("/notifications/1/dismiss")) return Promise.resolve(json({ ok: true }));
        return Promise.resolve(json({}));
      }),
    );

    await actions.refreshInbox();
    expect(ids(getState().inbox)).toEqual([1, 2]);

    const stale = actions.refreshInbox();
    await actions.dismissNotification(1);
    expect(ids(getState().inbox)).toEqual([2]);

    pending.release?.(json({ items: [notice(1), notice(2)], waiting: 0 }));
    await stale;
    await sleep(20);

    // The older answer was discarded; the follow-up read is authoritative.
    expect(ids(getState().inbox)).toEqual([2]);
  });

  it("coalesces concurrent refreshes into one request", async () => {
    const { actions } = await import("./appStore");
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (String(input).endsWith("/inbox")) {
          calls += 1;
          await sleep(10);
          return json({ items: [notice(1)], waiting: 0 });
        }
        return json({});
      }),
    );

    await Promise.all([actions.refreshInbox(), actions.refreshInbox(), actions.refreshInbox()]);

    expect(calls).toBe(1);
  });

  it("clears only the requested session's notices", async () => {
    const { actions, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.endsWith("/inbox")) {
          const decision: InboxItem = { ...notice(9, "S1"), notification_id: null };
          return json({ items: [notice(1, "S1"), notice(2, "S2"), decision], waiting: 1 });
        }
        return json({ ok: true });
      }),
    );

    await actions.refreshInbox();
    await actions.clearNotifications("S1");

    // The other session's notice and the decision row (no notification id) stay.
    expect(ids(getState().inbox)).toEqual([2, "S1"]);
  });
});

describe("legacy explore deep links", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      location: { hash: "#/s/EX/corpus", pathname: "/", search: "" },
      history: { replaceState: vi.fn() },
      addEventListener: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("opens the transcript for a removed research tab", async () => {
    const { actions, getState } = await import("./appStore");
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
        if (url.endsWith("/sessions/EX")) return json(detail("EX"));
        return json({ items: [], total: 0, limit: 60, offset: 0 });
      }),
    );

    await actions.boot();

    expect(getState().currentId).toBe("EX");
    expect(getState().tab).toBe("transcript");
  });
});

/** #plan-9 + #plan-10: the URL is state, and a failed request never says "empty". */
describe("shell routes and honest errors (#plan-9/#plan-10)", () => {
  let location: { hash: string; pathname: string; search: string };
  let pushed: string[];
  let replaced: string[];
  let handlers: Map<string, Array<() => void>>;

  const fail = (status: number, detail = "Internal Server Error"): Response =>
    new Response(JSON.stringify({ detail }), {
      status,
      headers: { "content-type": "application/json" },
    });

  const okFetch = (): unknown =>
    vi.fn(async (input: string) => {
      const url = String(input);
      const id = /\/sessions\/([^/]+)$/.exec(url)?.[1];
      if (url === "/auth/me") {
        return json({
          ok: true,
          authenticated: true,
          open_mode: false,
          auth_required: false,
          username: "operator",
        });
      }
      if (url === "/auth/session") return json({ ok: true, open_mode: false });
      if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
      if (url.includes("/state")) return json({ status: "done", pending: null, last_seq: 0 });
      if (url.endsWith("/goal")) return json(null);
      if (url.endsWith("/todos")) return json({ items: [] });
      if (id) return json(detail(id));
      if (url.startsWith("/ready")) return json({ status: "ready", nextflow: "25.10", llm: "ok" });
      if (url.startsWith("/pilot")) return json({ data_roots: [] });
      if (url.endsWith("/sessions")) return json({ items: [], total: 0, limit: 60, offset: 0 });
      if (url.endsWith("/inbox")) return json({ items: [], waiting: 0 });
      return json({ ok: true });
    });

  beforeEach(async () => {
    vi.resetModules();
    pushed = [];
    replaced = [];
    handlers = new Map();
    location = { hash: "", pathname: "/", search: "" };
    vi.stubGlobal("window", {
      location,
      history: {
        pushState: (_data: unknown, _title: string, url: string) => {
          const next = String(url);
          location.hash = next.startsWith("#") ? next : "";
          pushed.push(next);
        },
        replaceState: (_data: unknown, _title: string, url: string) => {
          const next = String(url);
          location.hash = next.startsWith("#") ? next : "";
          replaced.push(next);
        },
      },
      addEventListener: (type: string, handler: () => void) => {
        const list = handlers.get(type) ?? [];
        list.push(handler);
        handlers.set(type, list);
      },
    });
    vi.stubGlobal("fetch", okFetch());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const fire = (type: string): void => {
    for (const handler of handlers.get(type) ?? []) handler();
  };

  it("pushState on rail navigation and restores the view on hashchange", async () => {
    const { actions, getState } = await import("./appStore");
    await actions.boot();
    actions.navigateView("batch");
    expect(getState().view).toBe("batch");
    expect(pushed.at(-1)).toBe("#/batch");

    location.hash = "#/skills";
    fire("hashchange");
    await vi.waitFor(() => expect(getState().view).toBe("skills"));
    expect(pushed.at(-1)).toBe("#/batch");
  });

  it("popstate restores the deep-linked session and tab without new history", async () => {
    const { getState } = await import("./appStore");
    await (await import("./appStore")).actions.boot();
    location.hash = "#/s/EX/report";
    fire("popstate");
    await vi.waitFor(() => expect(getState().currentId).toBe("EX"));
    expect(getState().tab).toBe("report");
    expect(pushed).toEqual([]);
  });

  it("setTab pushes a session route and resetSession clears the hash", async () => {
    const { actions, getState } = await import("./appStore");
    await actions.openSession("S1");
    expect(getState().currentId).toBe("S1");
    await actions.setTab("cost");
    expect(pushed.at(-1)).toBe("#/s/S1/cost");
    actions.resetSession();
    expect(location.hash).toBe("");
    expect(getState().view).toBe("sessions");
    expect(getState().currentId).toBeNull();
  });

  it("ignores a tab switch when no session is open", async () => {
    const { actions, getState } = await import("./appStore");
    await actions.boot();
    actions.navigateView("inbox");
    const pushedBefore = pushed.length;
    await actions.setTab("report");
    expect(getState().view).toBe("inbox");
    expect(getState().tab).toBe("transcript");
    expect(pushed.length).toBe(pushedBefore);
  });

  it("keeps the #token= bootstrap intact and navigates afterwards", async () => {
    location.hash = "#token=launch-token";
    const { actions, getState } = await import("./appStore");
    await actions.boot();
    expect(location.hash).toBe("");
    expect(getState().booted).toBe(true);
    actions.navigateView("inbox");
    expect(pushed.at(-1)).toBe("#/inbox");
  });

  it("records a failed sessions refresh instead of leaving a false empty list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (String(input).endsWith("/sessions")) return fail(500);
        return json({ ok: true });
      }),
    );
    const { actions, getState } = await import("./appStore");
    await actions.refreshSessions();
    expect(getState().sessionsError).toBe("Не удалось загрузить анализы");
    expect(getState().sessions).toEqual([]);
  });

  it("records a failed session detail without opening a draft session", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (/\/sessions\/S1$/.test(url)) return fail(500);
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        return json({ ok: true });
      }),
    );
    const { actions, getState } = await import("./appStore");
    await actions.openSession("S1");
    expect(getState().currentId).toBe("S1");
    expect(getState().current).toBeNull();
    expect(getState().detailError).toBe("Не удалось загрузить сессию");
    expect(getState().loadingSession).toBe(false);
  });

  it("distinguishes a 404 report, an empty report and a 500 report", async () => {
    let reportStatus = 404;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.endsWith("/report")) {
          if (reportStatus === 500) return fail(500);
          if (reportStatus === 404) return fail(404);
          return new Response("", { status: 200, headers: { "content-type": "text/markdown" } });
        }
        const id = /\/sessions\/([^/]+)$/.exec(url)?.[1];
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (id) {
          const item = detail(id);
          return json({ ...item, session: { ...item.session, has_report: true } });
        }
        return json({ ok: true });
      }),
    );
    const { actions, getState } = await import("./appStore");
    await actions.openSession("S1");

    await actions.loadReport();
    expect(getState().report).toBeNull();
    expect(getState().reportError).toBeNull();

    reportStatus = 200;
    await actions.loadReport();
    expect(getState().report).toBe("");
    expect(getState().reportError).toBeNull();

    reportStatus = 500;
    await actions.loadReport();
    expect(getState().reportError).toBe("Не удалось загрузить отчёт");
  });

  it("records a failed pilot probe instead of claiming no data roots", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (String(input).endsWith("/pilot")) return fail(500);
        return json({ ok: true });
      }),
    );
    const { actions, getState } = await import("./appStore");
    await actions.refreshPilot();
    expect(getState().pilot).toBeNull();
    expect(getState().pilotError).toBe("Не удалось прочитать каталоги");
  });

  it("counts SSE reconnect attempts and clears them on a manual retry", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url.includes("/events?")) throw new Error("network down");
        if (url.includes("/state")) return json({ status: "running", pending: null });
        const id = /\/sessions\/([^/]+)$/.exec(url)?.[1];
        if (url.includes("/journal")) return json({ events: [], last_seq: 0, has_more: false });
        if (url.endsWith("/goal")) return json(null);
        if (url.endsWith("/todos")) return json({ items: [] });
        if (id) return json(detail(id, "running"));
        if (url.endsWith("/sessions")) return json({ items: [], total: 0, limit: 60, offset: 0 });
        if (url.endsWith("/inbox")) return json({ items: [], waiting: 0 });
        return json({ ok: true });
      }),
    );
    const { actions, getState } = await import("./appStore");
    await actions.openSession("S1");
    await sleep(30);
    expect(getState().streamAttempt).toBeGreaterThan(0);
    expect(getState().connected).toBe(false);

    actions.retryConnection();
    expect(getState().streamAttempt).toBe(0);
    actions.resetSession();
  });
});
