/** The start screen (spec §3.1): the composer, with Auto and Explore presets. */

export type WelcomeMode = "auto" | "explore";

export const WELCOME_TITLE = "Что проанализируем?";

export const WELCOME_SUB =
  "Опишите задачу и укажите папку с данными. Loom сам проверит данные, покажет план и отчёт — вы вмешиваетесь, когда посчитаете нужным.";

/** The two quick presets: Auto keeps the familiar start, Explore opens the ecosystem. */
export const WELCOME_MODES: { key: WelcomeMode; label: string; hint: string }[] = [
  { key: "auto", label: "Auto", hint: "Чат: агент выполняет задачи самостоятельно" },
  { key: "explore", label: "Explore", hint: "Исследовательская экосистема Loom Explore" },
];
