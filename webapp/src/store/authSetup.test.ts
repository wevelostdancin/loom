import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

/** `/auth/me` of a fresh deployment: no account exists yet. */
function freshDeployment(extra: Record<string, unknown> = {}) {
  return {
    ok: true,
    authenticated: false,
    open_mode: false,
    auth_required: true,
    username: null,
    setup_required: true,
    password_login: false,
    ...extra,
  };
}

/** `/auth/me` once an account exists. */
function signedIn(extra: Record<string, unknown> = {}) {
  return freshDeployment({
    authenticated: true,
    auth_required: false,
    username: "alice",
    setup_required: false,
    password_login: true,
    ...extra,
  });
}

const PILOT = {
  mode: "pilot_single_user",
  actor: "tester",
  data_roots: [],
  preflight_qc: false,
  sandbox: { enabled: false, allow_shell: false, memory_mb: 0 },
};

/** Answer the endpoints `loadShell` touches; null means "not mine". */
function shell(url: string): Response | null {
  if (url === "/inbox") return json({ items: [], waiting: 0 });
  if (url === "/pilot") return json(PILOT);
  if (url === "/ready") return json({ status: "ready", nextflow: "25.10", llm: "ok" });
  if (url.startsWith("/sessions")) return json({ items: [], total: 0, limit: 60, offset: 0 });
  return null;
}

function stubWindow(): void {
  vi.stubGlobal("window", {
    location: { hash: "", pathname: "/", search: "" },
    history: { replaceState: vi.fn() },
    addEventListener: vi.fn(),
  });
}

beforeEach(stubWindow);

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("authMode with the setup flag", () => {
  it("puts the first-run card ahead of open mode and an existing session", async () => {
    const { authMode } = await import("./appStore");
    // A remote deployment with no account at all.
    expect(authMode(freshDeployment() as never)).toBe("setup");
    // The first launch of a local install is loopback: the server reports open
    // mode and an authenticated caller, yet the account still has to be made.
    expect(
      authMode(
        freshDeployment({
          authenticated: true,
          open_mode: true,
          auth_required: false,
        }) as never,
      ),
    ).toBe("setup");
  });

  it("treats a server without the new fields as before", async () => {
    const { authMode } = await import("./appStore");
    // No `setup_required` (an older backend) must not invent a setup card.
    expect(
      authMode({
        ok: true,
        authenticated: true,
        open_mode: false,
        auth_required: false,
        username: "alice",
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
    expect(authMode(null)).toBe("password");
  });

  it("keeps the shell's background work off behind the setup card", async () => {
    const { shellUnlocked } = await import("./appStore");
    expect(shellUnlocked(freshDeployment() as never)).toBe(false);
    expect(shellUnlocked(signedIn() as never)).toBe(true);
  });
});

describe("first-run boot", () => {
  it("routes a fresh deployment to the setup card without loading the shell", async () => {
    const { actions, authMode, getState } = await import("./appStore");
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        calls.push(url);
        if (url === "/auth/logout") return json({ ok: true });
        if (url === "/auth/me") return json(freshDeployment());
        return shell(url) ?? json({ detail: "not stubbed" }, 404);
      }),
    );
    await actions.logout();
    calls.length = 0;

    await actions.boot();

    expect(getState().booted).toBe(true);
    expect(authMode(getState().auth)).toBe("setup");
    // Nothing but the probe: the shell must not load behind the card.
    expect(calls).toEqual(["/auth/me"]);
  });
});

describe("account setup (POST /auth/setup)", () => {
  it("creates the account and continues into the shell exactly like a sign-in", async () => {
    const { actions, authMode, getState } = await import("./appStore");
    const posted: unknown[] = [];
    const calls: string[] = [];
    let probes = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        calls.push(url);
        if (url === "/auth/logout") return json({ ok: true });
        if (url === "/auth/setup") {
          posted.push(JSON.parse(String(init?.body ?? "{}")));
          return json({ ok: true, username: "alice" }, 201);
        }
        if (url === "/auth/me") {
          probes += 1;
          // The probe before setup still sees the fresh deployment; the one
          // completeLogin runs afterwards sees the account and its cookie.
          return json(probes === 1 ? freshDeployment() : signedIn());
        }
        return shell(url) ?? json({ detail: "not stubbed" }, 404);
      }),
    );
    await actions.logout();
    await actions.boot();
    expect(authMode(getState().auth)).toBe("setup");

    const message = await actions.setup({ username: "alice", password: "s3cret-pass" });

    expect(message).toBeNull();
    expect(posted).toEqual([{ username: "alice", password: "s3cret-pass" }]);
    expect(getState().auth).toMatchObject({ authenticated: true, password_login: true });
    expect(authMode(getState().auth)).toBe("session");
    expect(calls.some((url) => url.startsWith("/sessions"))).toBe(true);
  });

  it("falls back to the login card when another tab configured the account first", async () => {
    const { actions, authMode, getState } = await import("./appStore");
    let probes = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url === "/auth/logout") return json({ ok: true });
        if (url === "/auth/setup") return json({ detail: "already configured" }, 409);
        if (url === "/auth/me") {
          probes += 1;
          return json(
            probes === 1
              ? freshDeployment()
              : signedIn({ authenticated: false, auth_required: true }),
          );
        }
        return shell(url) ?? json({ detail: "not stubbed" }, 404);
      }),
    );
    await actions.logout();
    await actions.boot();

    const message = await actions.setup({ username: "alice", password: "s3cret-pass" });

    expect(message).toBe("Аккаунт уже создан — войдите с паролем");
    expect(probes).toBe(2); // the stale setup card re-probed /auth/me
    expect(authMode(getState().auth)).toBe("password");
    expect(getState().auth?.setup_required).toBe(false);
  });

  it("explains a token deployment instead of pretending an account exists", async () => {
    const { actions, authMode, getState } = await import("./appStore");
    let probes = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url === "/auth/logout") return json({ ok: true });
        if (url === "/auth/setup") return json({ detail: "already configured" }, 409);
        if (url === "/auth/me") {
          probes += 1;
          // A loopback deployment with an API token: open mode, no password
          // account, so setup answers 409 and no password can be set here.
          return json(
            freshDeployment({
              authenticated: true,
              open_mode: true,
              auth_required: false,
              setup_required: false,
              password_login: false,
            }),
          );
        }
        return shell(url) ?? json({ detail: "not stubbed" }, 404);
      }),
    );
    await actions.logout();
    await actions.boot();

    const message = await actions.setup({ username: "alice", password: "s3cret-pass" });

    expect(message).toBe("Вход уже настроен на сервере — пароль задаётся вне интерфейса");
    expect(probes).toBe(2);
    expect(authMode(getState().auth)).toBe("session");
  });

  it("keeps the setup card and reports a short password inline", async () => {
    const { actions, authMode, getState } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input);
        if (url === "/auth/logout") return json({ ok: true });
        if (url === "/auth/setup") return json({ detail: "password too short" }, 400);
        if (url === "/auth/me") return json(freshDeployment());
        return shell(url) ?? json({ detail: "not stubbed" }, 404);
      }),
    );
    await actions.logout();
    await actions.boot();

    const message = await actions.setup({ username: "alice", password: "short" });

    expect(message).toBe("Пароль должен быть не короче 8 символов.");
    expect(authMode(getState().auth)).toBe("setup");
  });
});

describe("password change (POST /auth/password)", () => {
  it("posts the current and the new password", async () => {
    const { actions } = await import("./appStore");
    let body: unknown = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: string, init?: RequestInit) => {
        body = JSON.parse(String(init?.body ?? "{}"));
        return json({ ok: true });
      }),
    );

    const error = await actions.changePassword({
      current_password: "old-pass-1",
      new_password: "new-pass-1",
    });

    expect(error).toBeNull();
    expect(body).toEqual({ current_password: "old-pass-1", new_password: "new-pass-1" });
  });

  it("maps a wrong current password to one inline message", async () => {
    const { actions } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ detail: "invalid credentials" }, 401)),
    );

    expect(
      await actions.changePassword({
        current_password: "wrong-pass",
        new_password: "new-pass-1",
      }),
    ).toBe("Текущий пароль неверен");
  });

  it("maps a rejected new password to the length rule", async () => {
    const { actions } = await import("./appStore");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ detail: "password too short" }, 400)),
    );

    expect(
      await actions.changePassword({ current_password: "old-pass-1", new_password: "short" }),
    ).toBe("Пароль должен быть не короче 8 символов.");
  });
});

describe("auth client calls", () => {
  it("sends setup to POST /auth/setup as JSON", async () => {
    const { api } = await import("../api/client");
    let call: { url: string; method?: string; body?: unknown } | null = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        call = {
          url: String(input),
          method: init?.method,
          body: JSON.parse(String(init?.body ?? "null")),
        };
        return json({ ok: true, username: "alice" }, 201);
      }),
    );

    await api.setup({ username: "alice", password: "s3cret-pass" });

    expect(call).toEqual({
      url: "/auth/setup",
      method: "POST",
      body: { username: "alice", password: "s3cret-pass" },
    });
  });

  it("sends the password change to POST /auth/password as JSON", async () => {
    const { api } = await import("../api/client");
    let call: { url: string; method?: string; body?: unknown } | null = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        call = {
          url: String(input),
          method: init?.method,
          body: JSON.parse(String(init?.body ?? "null")),
        };
        return json({ ok: true });
      }),
    );

    await api.changePassword({ current_password: "old-pass-1", new_password: "new-pass-1" });

    expect(call).toEqual({
      url: "/auth/password",
      method: "POST",
      body: { current_password: "old-pass-1", new_password: "new-pass-1" },
    });
  });
});
