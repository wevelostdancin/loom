/** Display formatting shared by the shell and the views. */

import type { InteractionType, SessionStatus } from "../api/types";

// Intl formatters are expensive to construct and cheap to reuse; the transcript
// calls these per row, so build them once at module load.
const CLOCK = new Intl.DateTimeFormat("ru-RU", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});
const TIME = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });
const DAY = new Intl.DateTimeFormat("ru-RU", { day: "2-digit", month: "short" });

export const STATUS_LABEL: Record<SessionStatus, string> = {
  pending: "в очереди",
  running: "выполняется",
  waiting_hitl: "ждёт подтверждения",
  paused: "на паузе",
  done: "готово",
  failed: "ошибка",
  refused: "отказ",
  cancelled: "отменено",
};

export const STATUS_TONE: Record<SessionStatus, string> = {
  pending: "idle",
  running: "run",
  waiting_hitl: "wait",
  paused: "wait",
  done: "ok",
  failed: "err",
  refused: "idle",
  cancelled: "idle",
};

/** What a HITL stop asks the human to do, in plain Russian (D10). */
export const INTERACTION_LABEL: Record<InteractionType, string> = {
  approval: "подтверждение",
  choice: "выбор",
  correction: "исправление",
};

const VERDICT_LABEL: Record<string, string> = {
  supported: "подтверждено",
  refuted: "опровергнуто",
  inconclusive: "недостаточно данных",
  reproduced: "воспроизведено",
  reproduced_with_interventions: "воспроизведено с вмешательствами",
  requires_human_confirmation: "нужно подтверждение человека",
  not_reproduced_explained: "не воспроизведено (объяснено)",
  not_reproduced_unexplained: "не воспроизведено (без объяснения)",
  qc_pass: "QC: данные пригодны",
  qc_warn: "QC: на границе",
  qc_fail: "QC: данные некачественные",
  qc_unverifiable: "QC: недостаточно данных",
};

/** Translate a machine verdict; unknown values stay visible rather than vanish. */
export function formatVerdict(value: string): string {
  return VERDICT_LABEL[value] ?? value;
}

export function formatRelative(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "";
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return "";
  const delta = Math.max(0, now - time) / 1000;
  if (delta < 60) return "сейчас";
  if (delta < 3600) return `${Math.floor(delta / 60)} мин`;
  if (delta < 86400) {
    return TIME.format(new Date(time));
  }
  if (delta < 7 * 86400) return `${Math.floor(delta / 86400)} дн`;
  return DAY.format(new Date(time));
}

export function formatClock(iso: string | null | undefined): string {
  if (!iso) return "";
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return "";
  return CLOCK.format(new Date(time));
}

export function formatDuration(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) return "—";
  const total = Math.round(seconds);
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  if (minutes >= 60) return `${Math.floor(minutes / 60)} ч ${minutes % 60} мин`;
  if (minutes > 0) return `${minutes}:${String(rest).padStart(2, "0")}`;
  return `${rest} с`;
}

export function formatTokens(value: number | null | undefined): string {
  if (!value) return "0";
  if (value < 1000) return String(value);
  if (value < 1_000_000) return `${(value / 1000).toFixed(value < 10_000 ? 1 : 0)}k`;
  return `${(value / 1_000_000).toFixed(1)}M`;
}

export function formatBytes(value: number | null | undefined): string {
  if (!value || value < 0) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}

export function truncate(text: string | null | undefined, max = 120): string {
  if (!text) return "";
  const clean = text.replace(/\s+/g, " ").trim();
  return clean.length > max ? `${clean.slice(0, max - 1)}…` : clean;
}

/** Task title: the first meaningful line of a task or analysis.yaml. */
export function taskTitle(taskText: string | null | undefined, sessionId: string): string {
  if (taskText && taskText.trim()) return truncate(taskText, 90);
  return `Сессия ${sessionId.slice(0, 8)}`;
}

export function shortId(id: string): string {
  return id.length > 12 ? `${id.slice(0, 8)}…${id.slice(-4)}` : id;
}

/** Russian plural form for a counted noun (1 сессия / 2 сессии / 5 сессий). */
export function plural(count: number, one: string, few: string, many: string): string {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}
