/** The start screen (spec §3.1): the composer is the entry point. */

export const WELCOME_TITLE = "Что проанализируем?";

export const WELCOME_SUB =
  "Опишите задачу и укажите папку с данными. Loom сам проверит данные, покажет план и отчёт — вы вмешиваетесь, когда посчитаете нужным.";

/** Three clickable starter prompts; the click only fills the draft (#plan-13). */
export const WELCOME_EXAMPLES: { text: string }[] = [
  { text: "Сравнить экспрессию генов в контроле и обработке" },
  { text: "Оценить качество reads и подготовить QC-отчёт" },
  { text: "Найти варианты в последовательностях и объяснить их влияние" },
];
