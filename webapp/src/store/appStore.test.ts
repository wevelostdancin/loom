import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SessionDetail } from "../api/types";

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
