/**
 * Self-update: the pure decisions the Settings section makes, and the poll that
 * watches a running update.
 *
 * The server restarts under the poll, so a failed request is the expected case,
 * not an error. Keeping the wording and the state machine here lets them be
 * tested without a DOM, which this app's test environment does not provide.
 */

import type {
  SystemVersion,
  UpdateCheckResponse,
  UpdateState,
  UpdateStatusResponse,
} from "../api/types";

/** How often the page asks whether the restarted server is back. */
export const UPDATE_POLL_MS = 3_000;
/** An update that has not finished by then is reported, not waited on forever. */
export const UPDATE_TIMEOUT_MS = 10 * 60 * 1_000;

/** How loudly the check result is said. */
export type UpdateCheckTone = "muted" | "ok" | "warn" | "error";

export interface UpdateCheckView {
  tone: UpdateCheckTone;
  text: string;
}

/**
 * The sentence under "Проверить обновления".
 *
 * A native checkout and a server without an updater cannot update themselves:
 * they explain the manual path instead of offering a button that would fail.
 */
export function describeUpdateCheck(
  check: UpdateCheckResponse | null,
  checking: boolean,
): UpdateCheckView | null {
  if (checking) return { tone: "muted", text: "Проверяю обновления…" };
  if (!check) return null;
  if (!check.supported) {
    if (check.reason === "native") {
      return {
        tone: "muted",
        text: "Обновляйте через loom update: этот сервер запущен не в контейнере.",
      };
    }
    if (check.reason === "not-configured") {
      return { tone: "muted", text: "Обновление не настроено на сервере." };
    }
    return { tone: "muted", text: check.detail ?? "Обновление на этом сервере недоступно." };
  }
  if (check.available === true) {
    return {
      tone: "warn",
      text: check.image ? `Доступно обновление: ${check.image}` : "Доступно обновление.",
    };
  }
  if (check.available === false) {
    return { tone: "ok", text: "Обновлений нет: вы на последней сборке." };
  }
  return { tone: "warn", text: `Не удалось проверить: ${check.detail ?? "причина неизвестна"}.` };
}

/** "docker" / "native" in operator language. */
export function deployLabel(deploy: string | null): string {
  if (deploy === "docker") return "Docker-контейнер";
  if (deploy === "native") return "нативная установка";
  return deploy ?? "—";
}

const UPDATE_STATE_LABEL: Record<UpdateState, string> = {
  idle: "Простой",
  pulling: "Скачиваю образ",
  restarting: "Перезапускаю сервис",
  verifying: "Проверяю запуск",
  done: "Готово",
  failed: "Ошибка",
  rolled_back: "Откат на предыдущую сборку",
};

export function updateStateLabel(state: UpdateState | null): string {
  return state ? UPDATE_STATE_LABEL[state] : "…";
}

/** No further progress will come from these states. */
export function isTerminalUpdateState(state: UpdateState): boolean {
  return state === "done" || state === "failed" || state === "rolled_back";
}

/** A different process start time means the server restarted with the new image. */
export function shouldReload(before: string | null, after: string | null): boolean {
  return Boolean(before && after && before !== after);
}

/** The inline line under the section when an update failed or rolled back. */
export function updateFailureText(status: UpdateStatusResponse): string {
  const prefix =
    status.state === "rolled_back"
      ? "Обновление отменено, вернулась предыдущая сборка"
      : "Обновление не удалось";
  return status.detail ? `${prefix}: ${status.detail}.` : `${prefix}.`;
}

export interface UpdatePollOptions {
  /** `/system/version.started_at` of the process before the update. */
  beforeStartedAt: string | null;
  status: () => Promise<UpdateStatusResponse>;
  version: () => Promise<Pick<SystemVersion, "started_at">>;
  /** Every answered status, including the terminal one. */
  onStatus: (status: UpdateStatusResponse) => void;
  /** The restarted server answered: the page still runs the old build. */
  onReload: () => void;
  /** No finished update within the deadline. */
  onGiveUp: (detail: string) => void;
  intervalMs?: number;
  timeoutMs?: number;
  now?: () => number;
}

/**
 * Watch a self-update from the page that started it.
 *
 * A rejected request is expected (the API is restarting), so only an answered
 * status moves the UI; a changed `started_at` is the proof the new process is
 * up, and then the page reloads instead of rendering a stale build.
 */
export function pollUpdate(options: UpdatePollOptions): () => void {
  const {
    beforeStartedAt,
    status,
    version,
    onStatus,
    onReload,
    onGiveUp,
    intervalMs = UPDATE_POLL_MS,
    timeoutMs = UPDATE_TIMEOUT_MS,
    now = Date.now,
  } = options;
  const deadline = now() + timeoutMs;
  let stopped = false;
  let running = false;
  let timer: ReturnType<typeof setInterval> | null = null;

  const stop = () => {
    stopped = true;
    if (timer !== null) clearInterval(timer);
    timer = null;
  };

  const tick = async () => {
    if (stopped || running) return;
    running = true;
    try {
      if (now() >= deadline) {
        stop();
        const minutes = Math.round(timeoutMs / 60_000);
        onGiveUp(`Обновление не завершилось за ${minutes} мин — проверьте статус на сервере.`);
        return;
      }
      const [versionAnswer, statusAnswer] = await Promise.allSettled([version(), status()]);
      if (stopped) return;
      if (
        versionAnswer.status === "fulfilled" &&
        shouldReload(beforeStartedAt, versionAnswer.value.started_at)
      ) {
        stop();
        onReload();
        return;
      }
      // A rejected request is the restart itself: keep polling, say nothing.
      if (statusAnswer.status === "rejected") return;
      const next = statusAnswer.value;
      onStatus(next);
      if (isTerminalUpdateState(next.state)) stop();
    } finally {
      running = false;
    }
  };

  timer = setInterval(() => void tick(), intervalMs);
  return stop;
}
