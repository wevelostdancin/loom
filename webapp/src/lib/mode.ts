import type { RunMode } from "../api/types";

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
