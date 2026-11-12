/**
 * Run-summary grammar (the Hermes `run-summary` pattern, adapted).
 *
 * A chain header used to read "5 шагов" — a count that says how much happened
 * without saying what. A run reads better as one sentence with a fixed category
 * order: the same run always produces the same phrase, so two chains are
 * comparable at a glance.
 */

import { plural } from "../format";

type Category = "delegate" | "read" | "command" | "plan" | "query" | "skill" | "ask";

/** Fixed order: the phrase never reshuffles between two identical runs. */
const ORDER: Category[] = ["delegate", "read", "command", "plan", "query", "skill", "ask"];

const CATEGORY: Record<string, Category> = {
  read_file: "read",
  list_dir: "read",
  glob: "read",
  grep: "read",
  bash: "command",
  run_python: "command",
  run_plan: "plan",
  read_run: "plan",
  web_fetch: "query",
  literature: "query",
  ncbi: "query",
  uniprot: "query",
  pdb: "query",
  ensembl: "query",
  kegg: "query",
  skill: "skill",
  ask_user: "ask",
  todo_write: "ask",
  memory_add: "ask",
  // A delegation is the headline of a run: "запустил 2 подагента" says what the
  // chain did before it says what the child read (R2-B3).
  delegate: "delegate",
};

/**
 * The noun a category counts, in the accusative — the case a past-tense verb
 * takes ("выполнил 1 команду", "выполнил 21 команду"): [one, few, many].
 */
const NOUN: Record<Category, [string, string, string]> = {
  read: ["файл", "файла", "файлов"],
  command: ["команду", "команды", "команд"],
  plan: ["прогон", "прогона", "прогонов"],
  query: ["запрос", "запроса", "запросов"],
  skill: ["скилл", "скилла", "скиллов"],
  ask: ["вопрос", "вопроса", "вопросов"],
  delegate: ["подагента", "подагента", "подагентов"],
};

/** Past-tense verb per category: what the agent did, not what it is doing. */
const PAST: Record<Category, string> = {
  read: "просмотрел",
  command: "выполнил",
  plan: "запустил",
  query: "запросил",
  skill: "применил",
  ask: "уточнил",
  delegate: "запустил",
};

export interface RunStepLike {
  tool: string;
}

function count(steps: readonly RunStepLike[]): Map<Category, number> {
  const counts = new Map<Category, number>();
  for (const step of steps) {
    const category = CATEGORY[step.tool];
    if (!category) continue;
    counts.set(category, (counts.get(category) ?? 0) + 1);
  }
  return counts;
}

/**
 * One sentence for a run of steps: "прочитал 3 файла, выполнил 2 команды".
 * Empty when nothing maps (an unknown tool set), so the caller can fall back
 * to the plain step count.
 */
export function summarizeRun(steps: readonly RunStepLike[]): string {
  const counts = count(steps);
  const parts: string[] = [];
  for (const category of ORDER) {
    const amount = counts.get(category);
    if (!amount) continue;
    const [one, few, many] = NOUN[category];
    parts.push(`${PAST[category]} ${amount} ${plural(amount, one, few, many)}`);
  }
  return parts.join(", ");
}
