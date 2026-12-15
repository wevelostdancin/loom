import type { HitlProfile, RunMode } from "../api/types";

/**
 * Run trust labels (spec §3.3). `mode` stays the internal trust contract of a
 * run — reproduce is authoritative, explore claims no verdict — but the UI
 * names the trust, never the pipeline mode.
 */
export const MODE_LABEL: Record<RunMode, string> = {
  reproduce: "Авторитетно",
  explore: "Без вердикта",
};

export const MODE_FULL_LABEL: Record<RunMode, string> = {
  reproduce: "Авторитетно",
  explore: "Без вердикта",
};

export const MODE_HINT: Record<RunMode, string> = {
  reproduce: "Вердикт и RO-Crate авторитетны.",
  explore: "Сравнивать не с чем, verdict не заявляется.",
};

export function modeOf(value: string | null | undefined): RunMode {
  return value === "reproduce" ? "reproduce" : "explore";
}

/** The HITL toggle (spec §3.2): work alone, or stop at every step. */
export const HITL_PROFILES: HitlProfile[] = ["smart", "manual"];

export const HITL_LABEL: Record<HitlProfile, string> = {
  smart: "Сам",
  manual: "По шагам",
};

export const HITL_HINT: Record<HitlProfile, string> = {
  smart: "Агент работает сам и спрашивает, только когда заблокирован.",
  manual: "Агент останавливается после каждого шага — вы подтверждаете.",
};

export function hitlOf(value: string | null | undefined): HitlProfile {
  return value === "manual" ? "manual" : "smart";
}
