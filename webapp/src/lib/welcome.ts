/** The mode chooser the shell opens on (spec §3.1): Auto or Explore. */

export type WelcomeMode = "auto" | "explore";

export const WELCOME_TITLE = "С чего начнём?";

export const WELCOME_SUB =
  "Auto — чат: агент выполняет задачи сам. Explore — исследовательская экосистема: темы, корпус, гипотезы и отчёт.";

export const WELCOME_MODES: { key: WelcomeMode; label: string; hint: string }[] = [
  { key: "auto", label: "Auto", hint: "Чат: агент выполняет задачи самостоятельно" },
  { key: "explore", label: "Explore", hint: "Исследовательская экосистема Loom Explore" },
];
