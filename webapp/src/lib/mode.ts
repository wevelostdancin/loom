import type { AgentMode, HitlProfile, RunMode, TabKey } from "../api/types";

/**
 * Run trust labels (spec §3.3). `mode` stays the internal trust contract of a
 * run — reproduce is authoritative, explore claims no verdict — but the UI
 * names the trust, never the pipeline mode: the word "Explore" belongs to the
 * research ecosystem alone and is absent from the run copy.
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

/**
 * How the agent runs a session (spec §3.2): Auto, or the Explore ecosystem.
 * "manual" is no longer a mode — it became the HITL toggle of Auto and stays
 * readable only as a legacy value (see `agentModeOf`).
 */
export const AGENT_MODES: AgentMode[] = ["auto", "explore"];

export const AGENT_MODE_LABEL: Record<AgentMode, string> = {
  auto: "Авто",
  explore: "Explore",
};

export const AGENT_MODE_HINT: Record<AgentMode, string> = {
  auto: "Агент пройдёт задачу целиком и отчитается один раз; данные можно не указывать.",
  explore: "Исследование: читает данные и публичные базы, копит корпус и гипотезы.",
};

/** A legacy session stored `manual` as a mode: it reads as auto (spec §3.4). */
export function agentModeOf(value: string | null | undefined): AgentMode {
  return value === "explore" ? "explore" : "auto";
}

/** Whether the session belongs to the Explore ecosystem (corpus and topics). */
export function isExploreSession(
  session: { agent_mode?: string | null } | null | undefined,
): boolean {
  return agentModeOf(session?.agent_mode) === "explore";
}

/**
 * The panes an Explore session renders (spec §4.2): the chat plus the research
 * views. The cost view is an Auto-session pane, so it is absent here — an
 * Explore session keeps its token count in the mission strip instead.
 */
export const EXPLORE_TAB_KEYS: TabKey[] = [
  "transcript",
  "corpus",
  "hypotheses",
  "artifacts",
  "journal",
  "report",
];

/**
 * The tab an open session may actually render. A foreign tab (the cost view
 * carried over from an Auto analysis, a pasted deep link) would leave the
 * Explore panel blank, so it falls back to the transcript.
 */
export function tabForSession(
  tab: TabKey,
  session: { agent_mode?: string | null } | null | undefined,
): TabKey {
  if (!isExploreSession(session)) return tab;
  return EXPLORE_TAB_KEYS.includes(tab) ? tab : "transcript";
}

/** The HITL toggle of Auto (spec §3.2): work alone, or stop at every step. */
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

/**
 * Wire value for `POST /sessions` (spec §3.4): the manual profile still
 * travels as the legacy `agent_mode="manual"` alias, which the server stores
 * as auto + `hitl_profile="manual"`. An Explore session keeps its own profile.
 */
export function agentModeRequest(
  mode: AgentMode | "manual" | null | undefined,
  hitl: HitlProfile | null | undefined,
): AgentMode | "manual" {
  const resolved = agentModeOf(mode);
  if (resolved === "explore") return "explore";
  return hitlOf(hitl) === "manual" ? "manual" : "auto";
}
