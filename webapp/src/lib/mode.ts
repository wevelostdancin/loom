import type { AgentMode, RunMode } from "../api/types";

export const MODE_LABEL: Record<RunMode, string> = {
  reproduce: "Reproduce",
  explore: "Explore",
};

export const MODE_FULL_LABEL: Record<RunMode, string> = {
  reproduce: "Reproduce · авторитетно",
  explore: "Explore · без verdict",
};

export const MODE_HINT: Record<RunMode, string> = {
  reproduce: "Явный pipeline из analysis.yaml; verdict и RO-Crate авторитетны.",
  explore: "Пайплайн предлагает selector, выбор подтверждает человек; verdict не заявляется.",
};

export function modeOf(value: string | null | undefined): RunMode {
  return value === "reproduce" ? "reproduce" : "explore";
}

/** Run modes of the agent loop, in the order the composer offers them. */
export const AGENT_MODES: AgentMode[] = ["auto", "manual", "explore"];

export const AGENT_MODE_LABEL: Record<AgentMode, string> = {
  auto: "Авто",
  manual: "По шагам",
  explore: "Explore",
};

export const AGENT_MODE_HINT: Record<AgentMode, string> = {
  auto: "Агент пройдёт задачу целиком и отчитается один раз; данные можно не указывать.",
  manual: "Агент останавливается после профиля и каждого шага — вы подтверждаете.",
  explore: "Разведка: читает данные и публичные базы, спрашивает; run_plan — после подтверждения.",
};

export function agentModeOf(value: string | null | undefined): AgentMode {
  return value === "manual" || value === "explore" ? value : "auto";
}
