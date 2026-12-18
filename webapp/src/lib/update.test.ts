import { afterEach, describe, expect, it, vi } from "vitest";

import type { UpdateCheckResponse, UpdateState, UpdateStatusResponse } from "../api/types";

import {
  deployLabel,
  describeUpdateCheck,
  pollUpdate,
  shouldReload,
  updateFailureText,
  updateStateLabel,
  UPDATE_POLL_MS,
  UPDATE_TIMEOUT_MS,
} from "./update";

function check(overrides: Partial<UpdateCheckResponse> = {}): UpdateCheckResponse {
  return {
    supported: true,
    available: null,
    image: null,
    current_digest: null,
    latest_digest: null,
    checked_at: null,
    reason: null,
    detail: null,
    ...overrides,
  };
}

function status(state: UpdateState, detail: string | null = null): UpdateStatusResponse {
  return {
    state,
    started_at: "2026-11-13T07:00:00Z",
    finished_at: null,
    detail,
    target_digest: null,
    previous_digest: null,
  };
}

afterEach(() => {
  vi.useRealTimers();
});

describe("describeUpdateCheck", () => {
  it("says it is checking while the request is in flight", () => {
    expect(describeUpdateCheck(null, true)).toEqual({
      tone: "muted",
      text: "Проверяю обновления…",
    });
  });

  it("stays silent before the first check", () => {
    expect(describeUpdateCheck(null, false)).toBeNull();
  });

  it("tells a native deployment to use loom update", () => {
    const view = describeUpdateCheck(check({ supported: false, reason: "native" }), false);

    expect(view?.text).toContain("loom update");
    expect(view?.tone).toBe("muted");
  });

  it("explains a server without an updater instead of offering a button", () => {
    const view = describeUpdateCheck(check({ supported: false, reason: "not-configured" }), false);

    expect(view?.text).toContain("не настроено");
  });

  it("reports an available image by name", () => {
    const view = describeUpdateCheck(
      check({ available: true, image: "ghcr.io/wevelostdancin/loom:main" }),
      false,
    );

    expect(view).toEqual({
      tone: "warn",
      text: "Доступно обновление: ghcr.io/wevelostdancin/loom:main",
    });
  });

  it("says the deployment is up to date", () => {
    expect(describeUpdateCheck(check({ available: false }), false)).toEqual({
      tone: "ok",
      text: "Обновлений нет: вы на последней сборке.",
    });
  });

  it("keeps the server's reason when the registry cannot be read", () => {
    const view = describeUpdateCheck(
      check({ available: null, detail: "docker manifest inspect: denied" }),
      false,
    );

    expect(view?.tone).toBe("warn");
    expect(view?.text).toContain("docker manifest inspect: denied");
  });
});

describe("deployLabel", () => {
  it("names the two deployment kinds in operator language", () => {
    expect(deployLabel("docker")).toBe("Docker-контейнер");
    expect(deployLabel("native")).toBe("нативная установка");
    expect(deployLabel(null)).toBe("—");
  });
});

describe("updateStateLabel", () => {
  it("translates every state the updater reports", () => {
    expect(updateStateLabel("pulling")).toBe("Скачиваю образ");
    expect(updateStateLabel("restarting")).toBe("Перезапускаю сервис");
    expect(updateStateLabel("verifying")).toBe("Проверяю запуск");
    expect(updateStateLabel("rolled_back")).toBe("Откат на предыдущую сборку");
    expect(updateStateLabel(null)).toBe("…");
  });
});

describe("shouldReload", () => {
  it("reloads only when the process start time actually changed", () => {
    expect(shouldReload("2026-11-13T07:00:00Z", "2026-11-13T07:03:00Z")).toBe(true);
    expect(shouldReload("2026-11-13T07:00:00Z", "2026-11-13T07:00:00Z")).toBe(false);
    expect(shouldReload(null, "2026-11-13T07:03:00Z")).toBe(false);
    expect(shouldReload("2026-11-13T07:00:00Z", null)).toBe(false);
  });
});

describe("updateFailureText", () => {
  it("keeps the updater's detail for a failed pull", () => {
    const text = updateFailureText(status("failed", "docker pull: denied"));

    expect(text).toContain("не удалось");
    expect(text).toContain("docker pull: denied");
  });

  it("says the previous build is back after a rollback", () => {
    const text = updateFailureText(status("rolled_back", "health check timed out"));

    expect(text).toContain("предыдущая сборка");
    expect(text).toContain("health check timed out");
  });
});

describe("pollUpdate", () => {
  function setup(overrides: {
    beforeStartedAt?: string | null;
    version?: () => Promise<{ started_at: string }>;
    status?: () => Promise<UpdateStatusResponse>;
  }) {
    const onStatus = vi.fn();
    const onReload = vi.fn();
    const onGiveUp = vi.fn();
    const stop = pollUpdate({
      beforeStartedAt: overrides.beforeStartedAt ?? "old",
      version: overrides.version ?? (async () => ({ started_at: "old" })),
      status: overrides.status ?? (async () => status("pulling")),
      onStatus,
      onReload,
      onGiveUp,
    });
    return { onStatus, onReload, onGiveUp, stop };
  }

  it("reloads the page once the restarted server answers with a new start time", async () => {
    vi.useFakeTimers();
    const { onReload, onStatus, stop } = setup({
      version: async () => ({ started_at: "new" }),
    });

    await vi.advanceTimersByTimeAsync(UPDATE_POLL_MS);

    expect(onReload).toHaveBeenCalledTimes(1);
    // The reload wins: the old page must not paint a status from the new process.
    expect(onStatus).not.toHaveBeenCalled();
    stop();
  });

  it("reports a failed update with its detail and stops polling", async () => {
    vi.useFakeTimers();
    const statusFn = vi.fn(async () => status("failed", "pull denied"));
    const { onStatus, onReload, stop } = setup({ status: statusFn });

    await vi.advanceTimersByTimeAsync(UPDATE_POLL_MS);

    expect(onStatus).toHaveBeenCalledWith(
      expect.objectContaining({ state: "failed", detail: "pull denied" }),
    );
    await vi.advanceTimersByTimeAsync(UPDATE_POLL_MS * 3);
    expect(statusFn).toHaveBeenCalledTimes(1);
    expect(onReload).not.toHaveBeenCalled();
    stop();
  });

  it("keeps polling through the connection errors of a restarting API", async () => {
    vi.useFakeTimers();
    const statusFn = vi
      .fn<() => Promise<UpdateStatusResponse>>()
      .mockRejectedValueOnce(new TypeError("fetch failed"))
      .mockRejectedValueOnce(new TypeError("fetch failed"))
      .mockResolvedValueOnce(status("pulling"));
    const { onStatus, onGiveUp, stop } = setup({
      version: async () => {
        throw new TypeError("fetch failed");
      },
      status: statusFn,
    });

    await vi.advanceTimersByTimeAsync(UPDATE_POLL_MS * 3);

    expect(onStatus).toHaveBeenCalledWith(expect.objectContaining({ state: "pulling" }));
    expect(onGiveUp).not.toHaveBeenCalled();
    stop();
  });

  it("gives up after ten minutes without a finished update", async () => {
    vi.useFakeTimers();
    const { onGiveUp, stop } = setup({ status: async () => status("pulling") });

    await vi.advanceTimersByTimeAsync(UPDATE_TIMEOUT_MS);

    expect(onGiveUp).toHaveBeenCalledTimes(1);
    expect(onGiveUp.mock.calls[0]?.[0]).toContain("10");
    stop();
  });

  it("stops cleanly when the page unmounts", async () => {
    vi.useFakeTimers();
    const statusFn = vi.fn(async () => status("pulling"));
    const { onStatus, stop } = setup({ status: statusFn });

    stop();
    await vi.advanceTimersByTimeAsync(UPDATE_POLL_MS * 2);

    expect(statusFn).not.toHaveBeenCalled();
    expect(onStatus).not.toHaveBeenCalled();
  });
});
