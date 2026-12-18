import { describe, expect, it } from "vitest";

import type { Pending, SessionEvent } from "../../api/types";
import { foldEvents } from "../events";
import {
  activeStage,
  buildTranscript,
  defaultExpanded,
  formatSeconds,
  jumpTarget,
  stepsLabel,
  type AgentItem,
  type StageGroupItem,
  type TranscriptItem,
} from "./group";

const T0 = "2026-01-01T10:00:00.000Z";
const T1 = "2026-01-01T10:00:00.400Z";
const T2 = "2026-01-01T10:00:01.500Z";

function ev(
  seq: number,
  kind: string,
  payload: Record<string, unknown> = {},
  at: string | null = T0,
): SessionEvent {
  return { seq, kind, payload, created_at: at };
}

function types(items: TranscriptItem[]): string[] {
  return items.map((item) => item.type);
}

function group(items: TranscriptItem[], index = 0): StageGroupItem {
  const item = items[index];
  if (item?.type !== "stage") throw new Error(`item ${index} is ${item?.type ?? "missing"}`);
  return item;
}

describe("buildTranscript — shapes", () => {
  it("returns nothing for an empty journal", () => {
    expect(buildTranscript([], foldEvents([]), null)).toEqual([]);
    expect(buildTranscript([], foldEvents([]), { status: "pending" })).toEqual([]);
  });

  it("keeps the task as a user turn", () => {
    const items = buildTranscript([], foldEvents([]), {
      status: "running",
      task_text: "Найди дифференциально экспрессированные гены",
      created_at: T0,
    });
    expect(items).toHaveLength(1);
    expect(items[0]).toMatchObject({
      type: "user",
      text: "Найди дифференциально экспрессированные гены",
    });
    expect(items[0]?.type === "user" && items[0].clock).toBeTruthy();
  });

  it("turns one event into one single-step group without a duration", () => {
    const events = [ev(1, "stage", { node: "plan" }, T0)];
    const items = buildTranscript(events, foldEvents(events), null);
    expect(types(items)).toEqual(["stage"]);
    const plan = group(items);
    expect(plan.id).toBe("stage-1");
    expect(plan.label).toBe("План");
    expect(plan.stepCount).toBe(1);
    expect(plan.stepsLabel).toBe("1 шаг");
    expect(plan.durationLabel).toBeNull();
    expect(plan.steps[0]?.durationLabel).toBeNull();
    expect(plan.steps[0]?.clock).toBeTruthy();
  });

  it("merges consecutive events of the same node into one group", () => {
    const events = [
      ev(1, "stage", { node: "plan" }, T0),
      ev(2, "agent_step", { node: "plan", mode: "react" }, T1),
      ev(3, "stage", { node: "prepare_params" }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(types(items)).toEqual(["stage", "stage"]);
    expect(group(items, 0).steps).toHaveLength(2);
    expect(group(items, 1).label).toBe("Параметры");
  });
});

describe("buildTranscript — durations", () => {
  it("derives row and group durations from consecutive timestamps", () => {
    const events = [
      ev(1, "stage", { node: "plan" }, T0),
      ev(2, "stage", { node: "prepare_params" }, T1),
      ev(3, "verdict", { verdict: "supported" }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "done" });
    const plan = group(items);
    expect(plan.steps[0]?.durationLabel).toBe("0.4 s");
    expect(plan.durationLabel).toBe("0.4 s");
    expect(group(items, 1).steps[0]?.durationLabel).toBe("1.1 s");
    expect(items[items.length - 1]).toMatchObject({ type: "completion" });
  });

  it("omits durations when timestamps are missing", () => {
    const events = [
      ev(1, "stage", { node: "plan" }, null),
      ev(2, "stage", { node: "prepare_params" }, null),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(group(items, 0).steps[0]?.durationLabel).toBeNull();
    expect(group(items, 0).durationLabel).toBeNull();
    expect(group(items, 1).steps[0]?.durationLabel).toBeNull();
  });

  it("uses the final event's trailing gap for the last row when a timestamp is known", () => {
    const events = [ev(1, "stage", { node: "plan" }, T0), ev(2, "done", {}, T1)];
    const items = buildTranscript(events, foldEvents(events), {
      status: "done",
      created_at: T0,
      updated_at: T1,
    });
    expect(group(items).steps[0]?.durationLabel).toBe("0.4 s");
    const completion = items[items.length - 1];
    expect(completion).toMatchObject({ type: "completion", durationLabel: "0.4 s" });
  });
});

describe("buildTranscript — journal edge cases", () => {
  it("ignores a duplicate seq", () => {
    const events = [
      ev(1, "stage", { node: "plan" }, T0),
      ev(1, "stage", { node: "plan" }, T0),
      ev(2, "verdict", { verdict: "supported" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events), null);
    expect(types(items)).toEqual(["stage", "verdict"]);
    expect(group(items).steps).toHaveLength(1);
  });

  it("ignores unknown kinds and keeps pipeline ticks out of the log", () => {
    const events = [
      ev(1, "stage", { node: "run_pipeline" }, T0),
      ev(2, "telemetry", { whatever: true }, T0),
      ev(3, "pipeline_progress", { process: "FASTQC", status: "running" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(types(items)).toEqual(["stage", "processes"]);
    expect(group(items).steps).toHaveLength(1);
    expect(items[1]).toMatchObject({ type: "processes", running: 1 });
  });

  it("orders errors inside the group and keeps the verdict after them", () => {
    const events = [
      ev(1, "stage", { node: "run_pipeline" }, T0),
      ev(2, "error", { error: "STAR failed" }, T1),
      ev(3, "stage", { node: "interpret" }, T2),
      ev(4, "verdict", { verdict: "inconclusive" }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "failed" });
    expect(types(items)).toEqual(["stage", "stage", "verdict", "completion"]);
    const failed = group(items, 0);
    expect(failed.status).toBe("error");
    expect(failed.statusLabel).toBe("ошибка");
    expect(failed.steps.map((step) => step.status)).toEqual(["done", "error"]);
    expect(failed.steps[1]?.label).toContain("STAR failed");
    expect(items[2]).toMatchObject({ type: "verdict", verdict: "inconclusive" });
    expect(items[3]).toMatchObject({ type: "completion", status: "failed" });
  });

  it("marks the last stage of an unfinished session as active", () => {
    const events = [ev(1, "stage", { node: "plan" }, T0)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(group(items).active).toBe(true);
    expect(group(items).status).toBe("running");
    expect(activeStage(items)?.id).toBe("stage-1");
    expect(activeStage(buildTranscript(events, foldEvents(events), { status: "done" }))).toBeNull();
    const paused = buildTranscript(events, foldEvents(events), { status: "waiting_hitl" });
    expect(group(paused).statusLabel).toBe("ожидает решения");
    expect(group(paused).active).toBe(true);
  });
});

describe("buildTranscript — gates", () => {
  const pending: Pending = {
    type: "params",
    content: { threads: 8, memory: "32GB" },
    created_at: T1,
  };

  it("renders the current gate as a hitl card at its event position", () => {
    const events = [
      ev(1, "stage", { node: "prepare_params" }, T0),
      ev(2, "hitl_pending", { type: "params", content: pending.content }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events, pending), { status: "waiting_hitl" });
    expect(types(items)).toEqual(["stage", "hitl"]);
    expect(items[1]).toMatchObject({ type: "hitl", id: "hitl-2", gateType: "params" });
  });

  it("keeps the live gate when the snapshot predates the journal", () => {
    const events = [ev(1, "hitl_pending", { type: "params", content: {} }, T0)];
    // The detail snapshot was read before the gate was journaled (last_seq 0).
    const items = buildTranscript(events, foldEvents(events, null, 0), {
      status: "waiting_hitl",
    });
    expect(types(items)).toEqual(["hitl"]);
  });

  it("keeps a resolved gate as a chronological row instead of a dead card", () => {
    const events = [ev(1, "hitl_pending", { type: "params", content: {} }, T0)];
    const items = buildTranscript(events, foldEvents(events, null), { status: "running" });
    expect(types(items)).toEqual(["stage"]);
    expect(group(items).statusLabel).toBe("готово");
    expect(group(items).steps[0]?.kind).toBe("hitl_pending");
  });

  it("marks a gate that was answered as a settled row, not a waiting card", () => {
    const events = [
      ev(1, "hitl_pending", { type: "effect_approval", content: { tool: "download" } }, T0),
      ev(2, "hitl_resolved", { decision: "approve" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events, null), { status: "running" });

    expect(types(items)).toEqual(["stage"]);
    expect(group(items).statusLabel).toBe("готово");
    expect(group(items).steps.map((step) => step.kind)).toEqual(["hitl_pending", "hitl_resolved"]);
  });

  it("appends a gate that only exists in the server snapshot", () => {
    const items = buildTranscript([], foldEvents([], pending), { status: "waiting_hitl" });
    expect(types(items)).toEqual(["hitl"]);
  });

  it("does not revive an answered gate when the live one is outside the window", () => {
    // The replay window is bounded (ten pages of 500 events): the gate the
    // snapshot names (seq 900) was never loaded, while an older gate of the
    // same type sits in the window and was answered. Matching by type alone
    // rendered that old row as the live card and dropped the snapshot card.
    const events = [
      ev(1, "stage", { node: "prepare_params" }, T0),
      ev(3, "hitl_pending", { type: "params", content: { threads: 2 } }, T0),
      ev(4, "hitl_resolved", { decision: "approve" }, T0),
    ];
    const live: Pending = { type: "params", content: { threads: 8 }, created_at: T2 };
    const items = buildTranscript(events, foldEvents(events, live, 1000), {
      status: "waiting_hitl",
    });

    expect(types(items)).toEqual(["stage", "stage", "hitl"]);
    // The old gate stays a settled row, in its place.
    expect(group(items, 1).statusLabel).toBe("готово");
    expect(group(items, 1).steps.map((step) => step.kind)).toEqual([
      "hitl_pending",
      "hitl_resolved",
    ]);
    // The live gate is the snapshot card, appended at the end.
    const last = items.at(-1);
    expect(last).toMatchObject({ type: "hitl", id: "hitl-pending", gateType: "params" });
    expect(last?.type === "hitl" ? last.pending : null).toEqual(live);
  });

  it("treats a same-type gate older than the snapshot as answered", () => {
    // No hitl_resolved survived the window (a path cleared the row without
    // publishing one): the snapshot row is newer than the event, so it is a
    // different gate and the journal row is history.
    const events = [ev(2, "hitl_pending", { type: "params", content: {} }, T0)];
    const live: Pending = { type: "params", content: { threads: 8 }, created_at: T2 };
    const items = buildTranscript(events, foldEvents(events, live, 1000), {
      status: "waiting_hitl",
    });

    expect(types(items)).toEqual(["stage", "hitl"]);
    expect(items.at(-1)).toMatchObject({ type: "hitl", id: "hitl-pending", gateType: "params" });
  });
});

describe("buildTranscript — completion", () => {
  it("adds a completion card for terminal sessions with process count", () => {
    const events = [
      ev(1, "stage", { node: "run_pipeline" }, T0),
      ev(2, "pipeline_progress", { process: "FASTQC", status: "completed" }, T1),
      ev(3, "verdict", { verdict: "supported" }, T1),
      ev(4, "done", { status: "done" }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), {
      status: "done",
      created_at: T0,
      updated_at: T2,
    });
    expect(items[items.length - 1]).toMatchObject({
      type: "completion",
      status: "done",
      verdict: "supported",
      processCount: 1,
      durationLabel: "1.5 s",
    });
  });

  it("maps a cancelled done event to a cancelled completion", () => {
    const events = [ev(1, "done", { status: "cancelled", analysis: true }, T1)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(items[0]).toMatchObject({ type: "completion", status: "cancelled" });
  });

  it("maps a refused session to a refusal completion, not a success", () => {
    const events = [ev(1, "stage", { node: "select_pipeline" }, T0)];
    const items = buildTranscript(events, foldEvents(events), { status: "refused" });
    expect(items[items.length - 1]).toMatchObject({ type: "completion", status: "refused" });
  });

  it("reads the refusal from a done frame when the summary still says running", () => {
    const events = [ev(1, "done", { status: "refused", analysis: true }, T1)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(items[0]).toMatchObject({ type: "completion", status: "refused" });
  });
});

describe("formatting helpers", () => {
  it("formats durations in seconds and minutes", () => {
    expect(formatSeconds(null)).toBeNull();
    expect(formatSeconds(0)).toBeNull();
    expect(formatSeconds(0.04)).toBe("0 s");
    expect(formatSeconds(0.42)).toBe("0.4 s");
    expect(formatSeconds(3.24)).toBe("3.2 s");
    expect(formatSeconds(42.4)).toBe("42 s");
    expect(formatSeconds(125)).toBe("2:05");
    expect(formatSeconds(Number.NaN)).toBeNull();
  });

  it("pluralises the step count", () => {
    expect(stepsLabel(1)).toBe("1 шаг");
    expect(stepsLabel(3)).toBe("3 шага");
    expect(stepsLabel(5)).toBe("5 шагов");
  });
});

describe("buildTranscript — profile report", () => {
  it("renders the profile as its own card", () => {
    const events = [
      ev(
        1,
        "profile_report",
        {
          report: {
            data_dir: "run1",
            kind: "wgs",
            layout: "paired",
            n_samples: 1,
            summary: ["wgs data, paired layout, 1 sample(s)"],
            risks: [
              {
                code: "adapters_present",
                level: "warning",
                message: "adapter sequence is still in the reads",
              },
            ],
            options: [
              { mode: "auto", description: "run the whole chain unattended" },
              { mode: "manual", description: "review the risks and run step by step" },
            ],
          },
        },
        T0,
      ),
    ];

    const items = buildTranscript(events, foldEvents(events), { status: "running" });

    expect(types(items)).toEqual(["profile"]);
    const profile = items[0];
    expect(profile?.type).toBe("profile");
    if (profile?.type !== "profile") throw new Error("expected a profile card");
    expect(profile.dataDir).toBe("run1");
    expect(profile.kind).toBe("wgs");
    expect(profile.nSamples).toBe(1);
    expect(profile.risks).toEqual([
      {
        code: "adapters_present",
        level: "warning",
        message: "adapter sequence is still in the reads",
      },
    ]);
    expect(profile.options.map((option) => option.mode)).toEqual(["auto", "manual"]);
  });
});

describe("buildTranscript — agent chain", () => {
  const call = (tool: string, rationale: string, extra: Record<string, unknown> = {}) => ({
    node: tool,
    tool,
    action: tool,
    outcome: "ok",
    rationale,
    arguments: extra,
    observation: "",
  });

  it("renders consecutive tool calls as one agent chain", () => {
    const events = [
      ev(1, "agent_step", call("list_dir", "Посмотрю, что в папке", { path: "data" }), T0),
      ev(2, "agent_step", call("read_run", "Прочитаю прогон", { run_id: "run-1" }), T1),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(types(items)).toEqual(["agent"]);
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.label).toBe("Агент");
    expect(agent.stepCount).toBe(2);
    expect(agent.stepsLabel).toBe("2 шага");
    expect(agent.steps.map((step) => step.label)).toEqual(["Список файлов", "Чтение прогона"]);
    expect(agent.steps[0]?.thought).toBe("Посмотрю, что в папке");
    expect(agent.steps[0]?.args).toBe("path=data");
    // Still working: the last chain is the live one.
    expect(agent.active).toBe(true);
    expect(agent.status).toBe("running");
  });

  it("keeps the reason, arguments and the clipped observation on a step", () => {
    const events = [
      ev(
        1,
        "agent_step",
        {
          ...call("read_logs", "Читаю лог упавшего шага", { run_id: "run-1" }),
          outcome: "error",
          observation: "ERROR ~ process TRIM failed: no such file",
        },
        T0,
      ),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "failed" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.steps[0]?.observation).toContain("TRIM failed");
    expect(agent.steps[0]?.status).toBe("error");
    expect(agent.status).toBe("error");
  });

  it("ends the chain when a stage event arrives", () => {
    const events = [
      ev(1, "agent_step", call("list_dir", "Смотрю папку"), T0),
      ev(2, "stage", { node: "plan" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(types(items)).toEqual(["agent", "stage"]);
  });

  it("still folds a legacy agent_step without a tool into the stage ledger", () => {
    const events = [ev(1, "agent_step", { node: "generate", mode: "react" }, T0)];
    const items = buildTranscript(events, foldEvents(events), null);
    expect(types(items)).toEqual(["stage"]);
    expect(group(items).label).toBe("Генерация");
  });
});

describe("buildTranscript — live agent chain", () => {
  const failed = [
    ev(1, "agent_step", {
      node: "wait_run",
      tool: "wait_run",
      action: "wait_run",
      outcome: "error",
      rationale: "Жду прогон",
      observation: "timeout: run still running",
    }),
  ];

  it("stays running while the loop can still recover from a failed step", () => {
    const items = buildTranscript(failed, foldEvents(failed), { status: "running" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.status).toBe("running");
    expect(agent.active).toBe(true);
    // The failed step itself keeps its own tone.
    expect(agent.steps[0]?.status).toBe("error");
  });

  it("reports the failure once the run is over", () => {
    const items = buildTranscript(failed, foldEvents(failed), { status: "failed" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.status).toBe("error");
    expect(agent.active).toBe(false);
  });
});

describe("buildTranscript — completed chain with a recovered step", () => {
  it("does not label a finished run as failed because one tool call errored", () => {
    const events = [
      ev(
        1,
        "agent_step",
        {
          node: "wait_run",
          tool: "wait_run",
          action: "wait_run",
          outcome: "error",
          rationale: "Жду прогон",
          observation: "timeout",
        },
        T0,
      ),
      ev(
        2,
        "agent_step",
        {
          node: "read_logs",
          tool: "read_logs",
          action: "read_logs",
          outcome: "ok",
          rationale: "Прогон всё-таки завершился",
          observation: "done",
        },
        T1,
      ),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "done" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.status).toBe("done");
    expect(agent.steps[0]?.status).toBe("error");
    expect(agent.steps[1]?.status).toBe("done");
  });
});

describe("buildTranscript — chain continuity", () => {
  it("keeps one chain across pipeline progress ticks", () => {
    const call = (tool: string, rationale: string) => ({
      node: tool,
      tool,
      action: tool,
      outcome: "ok",
      rationale,
      arguments: {},
      observation: "",
    });
    const events = [
      ev(1, "agent_step", call("run_pipeline", "Запускаю QC"), T0),
      ev(2, "pipeline_progress", { process: "QC", status: "running" }, T1),
      ev(3, "agent_step", call("read_logs", "Читаю лог"), T2),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    // The progress tick still feeds the process card; it just does not cut the
    // chain into two blocks.
    const chains = items.filter((item) => item.type === "agent");
    expect(chains).toHaveLength(1);
    const agent = chains[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.steps).toHaveLength(2);
  });
});

describe("buildTranscript — plan tools", () => {
  const call = (tool: string, extra: Record<string, unknown> = {}) => ({
    node: tool,
    tool,
    action: tool,
    outcome: "ok",
    rationale: "решение",
    arguments: extra,
    observation: "",
  });

  it("labels run_plan and read_run without the raw tool id", () => {
    const events = [
      ev(1, "agent_step", call("run_plan", { proposal: { goal: "QC" } }), T0),
      ev(2, "agent_step", call("read_run", { run_id: "run-1" }), T1),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.steps.map((step) => step.label)).toEqual(["Запуск плана", "Чтение прогона"]);
    for (const step of agent.steps) {
      expect(step.label).not.toContain("run_plan");
      expect(step.label).not.toContain("read_run");
    }
  });
});

describe("buildTranscript — warnings and recovery", () => {
  it("keeps an accepted-without-exit-code warning visible in the stage", () => {
    const events = [
      ev(1, "stage", { node: "interpret" }, T0),
      ev(2, "warning", { code: "exit_code_unknown", run_id: "run-1", actor: "operator" }, T1),
      ev(3, "done", { status: "done" }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), {
      status: "done",
      created_at: T0,
      updated_at: T2,
    });
    const interpret = group(items, 0);
    expect(interpret.steps.map((step) => step.kind)).toEqual(["stage", "warning"]);
    expect(interpret.steps[1]?.status).toBe("warn");
    expect(interpret.steps[1]?.label).toContain("exit_code_unknown");
  });

  it("renders a warning with no open stage as its own group", () => {
    const events = [ev(1, "warning", { code: "exit_code_unknown" }, T0)];
    const items = buildTranscript(events, foldEvents(events), { status: "done" });
    const warning = group(items, 0);
    expect(warning.label).toBe("Предупреждение");
    expect(warning.status).toBe("warn");
  });

  it("narrates a recovery as one group of informational rows", () => {
    const events = [
      ev(1, "recovery_started", { runtime: "agent", open_runs: ["run-1"] }, T0),
      ev(2, "recovery_adopted", { run_ids: ["run-1"] }, T1),
      ev(3, "recovery_resumed", { runtime: "agent", open_runs: [] }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    const recovery = group(items, 0);
    expect(recovery.label).toBe("Восстановление");
    expect(recovery.status).toBe("info");
    expect(recovery.statusLabel).toBe("сведения");
    expect(recovery.steps.map((step) => step.kind)).toEqual([
      "recovery_started",
      "recovery_adopted",
      "recovery_resumed",
    ]);
    expect(recovery.steps[0]?.label).toContain("agent");
    expect(recovery.steps[0]?.label).not.toBe("recovery_started");
  });
});

describe("buildTranscript — live conversation", () => {
  it("renders an assistant commentary event as a chat message", () => {
    const events = [ev(1, "assistant", { text: "Сначала посмотрю данные" }, T0)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });

    expect(types(items)).toEqual(["assistant"]);
    expect(items[0]).toMatchObject({
      type: "assistant",
      id: "assistant-1",
      text: "Сначала посмотрю данные",
    });
  });

  it("renders the operator's own message as a user turn", () => {
    const events = [ev(1, "user_message", { text: "и ещё прочитай отчёт" }, T1)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });

    expect(types(items)).toEqual(["user"]);
    expect(items[0]).toMatchObject({
      type: "user",
      id: "user-1",
      text: "и ещё прочитай отчёт",
    });
  });

  it("does not duplicate the task turn when the journal echoes it", () => {
    const task = "Найди дифференциально экспрессированные гены";
    const events = [
      ev(1, "user_message", { text: task }, T0),
      ev(2, "user_message", { text: "и ещё прочитай отчёт" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events), {
      status: "running",
      task_text: task,
    });

    expect(types(items)).toEqual(["user", "user"]);
    expect(items.map((item) => item.type === "user" && item.text)).toEqual([
      task,
      "и ещё прочитай отчёт",
    ]);
  });

  it("keeps a later operator message that repeats the task text", () => {
    const task = "продолжай";
    const events = [
      ev(1, "user_message", { text: task }, T0),
      ev(2, "user_message", { text: task, source: "operator" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events), {
      status: "running",
      task_text: task,
    });

    expect(types(items)).toEqual(["user", "user"]);
  });
});

describe("buildTranscript — tool_started and its result", () => {
  it("merges a start with its agent_step result into one settled row", () => {
    const events = [
      ev(
        1,
        "tool_started",
        {
          call_id: "call-1",
          tool: "run_python",
          rationale: "Строю график",
          arguments: { code: "plt.plot(x)" },
        },
        T0,
      ),
      ev(
        2,
        "agent_step",
        {
          call_id: "call-1",
          tool: "run_python",
          outcome: "ok",
          observation: "saved plots/plot-1.png",
          artifacts: ["plots/plot-1.png"],
        },
        T1,
      ),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });

    expect(types(items)).toEqual(["agent"]);
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    // One call is one row: the result settles the row the start opened.
    expect(agent.steps).toHaveLength(1);
    const step = agent.steps[0];
    expect(step).toMatchObject({
      tool: "run_python",
      thought: "Строю график",
      status: "done",
      statusLabel: "готово",
      observation: "saved plots/plot-1.png",
      artifacts: ["plots/plot-1.png"],
      args: "code=plt.plot(x)",
    });
    // The clock is the start of the call; the duration is start → settle.
    expect(step?.clock).toBeTruthy();
    expect(step?.durationSeconds).toBeCloseTo(0.4);
    expect(step?.durationLabel).toBe("0.4 s");
  });

  it("shows a started call as running until its result arrives", () => {
    const events = [ev(1, "tool_started", { call_id: "call-1", tool: "bash" }, T0)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");

    expect(agent.steps).toHaveLength(1);
    expect(agent.steps[0]?.status).toBe("running");
    expect(agent.steps[0]?.statusLabel).toBe("выполняется");
    expect(agent.active).toBe(true);
  });

  it("keeps the measured duration against the next known timestamp", () => {
    const events = [
      ev(1, "tool_started", { call_id: "call-1", tool: "bash" }, T0),
      ev(2, "agent_step", { call_id: "call-1", tool: "bash", outcome: "ok" }, T1),
      // The neighbour's gap would stretch the settled row to 1.5 s.
      ev(3, "tool_started", { call_id: "call-2", tool: "bash" }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");

    expect(agent.steps).toHaveLength(2);
    expect(agent.steps[0]?.durationSeconds).toBeCloseTo(0.4);
  });

  it("keeps a result without a matching start as its own row (old journal)", () => {
    const events = [ev(1, "agent_step", { tool: "bash", outcome: "ok", observation: "ok" }, T0)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.steps).toHaveLength(1);
    expect(agent.steps[0]?.status).toBe("done");
  });

  it("drops a step's commentary that the assistant block already said", () => {
    const started = [
      ev(1, "assistant", { text: "Посмотрю папку" }, T0),
      ev(
        2,
        "tool_started",
        {
          call_id: "c1",
          tool: "list_dir",
          rationale: "Посмотрю папку",
          arguments: { path: "data" },
        },
        T1,
      ),
    ];
    const items = buildTranscript(started, foldEvents(started), { status: "running" });
    expect(types(items)).toEqual(["assistant", "agent"]);
    const agent = items[1];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    expect(agent.steps[0]?.thought).toBe("");

    const legacy = [
      ev(1, "assistant", { text: "Посмотрю папку" }, T0),
      ev(2, "agent_step", { tool: "list_dir", rationale: "Посмотрю папку", outcome: "ok" }, T1),
    ];
    const legacyItems = buildTranscript(legacy, foldEvents(legacy), { status: "running" });
    const legacyAgent = legacyItems[1];
    if (legacyAgent?.type !== "agent") throw new Error("expected an agent chain");
    expect(legacyAgent.steps[0]?.thought).toBe("");
  });

  it("drops the echoed commentary on every call of the batch, not just the first", () => {
    const events = [
      ev(1, "assistant", { text: "Посмотрю папку" }, T0),
      ev(2, "tool_started", { call_id: "c1", tool: "list_dir", rationale: "Посмотрю папку" }, T0),
      ev(3, "tool_started", { call_id: "c2", tool: "glob", rationale: "Посмотрю папку" }, T0),
      ev(4, "agent_step", { call_id: "c1", tool: "list_dir", outcome: "ok", observation: "a" }, T1),
      ev(5, "agent_step", { call_id: "c2", tool: "glob", outcome: "ok", observation: "b" }, T2),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    const agent = items[1];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");

    // Two calls, two rows: each start settles with its own result.
    expect(agent.steps).toHaveLength(2);
    // The turn's words stay in the assistant message, above every row.
    expect(agent.steps.map((step) => step.thought)).toEqual(["", ""]);
    expect(agent.steps.map((step) => step.status)).toEqual(["done", "done"]);
  });
});

describe("jumpTarget", () => {
  it("points at the live agent chain when there is no stage ledger", () => {
    const events = [
      ev(1, "user_message", { text: "привет" }, T0),
      ev(2, "tool_started", { call_id: "c1", tool: "list_dir" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });

    expect(activeStage(items)).toBeNull();
    const target = jumpTarget(items);
    expect(target?.type).toBe("agent");
    expect(target?.id).toBe("agent-2");
  });

  it("prefers the running stage group when the run has one", () => {
    const events = [ev(1, "stage", { node: "plan" }, T0)];
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(jumpTarget(items)?.id).toBe("stage-1");
  });

  it("returns nothing once the chain is settled", () => {
    const events = [
      ev(1, "agent_step", { tool: "list_dir", outcome: "ok" }, T0),
      ev(2, "done", { status: "done" }, T1),
    ];
    const items = buildTranscript(events, foldEvents(events), { status: "done" });
    expect(jumpTarget(items)).toBeNull();
  });
});

describe("buildTranscript — conversation", () => {
  it("renders the final answer as an assistant message, not a report card", () => {
    const events = [
      ev(1, "agent_step", {
        tool: "read_file",
        action: "read_file",
        rationale: "прочитаю файл",
        arguments: { path: "notes.md" },
        observation: "ok",
      }),
      ev(2, "agent_step", { action: "final", final: "привет, вот ответ" }),
      ev(3, "done", { status: "done", analysis: false }),
    ];
    const fold = foldEvents(events);
    const items = buildTranscript(events, fold, { status: "done", task_text: "привет" });

    expect(types(items)).toEqual(["user", "agent", "assistant"]);
    expect(items[2]).toMatchObject({ type: "assistant", text: "привет, вот ответ" });
    expect(fold.analysis).toBe(false);
  });

  it("keeps the completion card for an analysis", () => {
    const events = [
      ev(1, "agent_step", { tool: "run_plan", action: "run_plan", observation: "ok" }),
      ev(2, "agent_step", { action: "final", final: "анализ готов" }),
      ev(3, "done", { status: "done", analysis: true }),
    ];
    const fold = foldEvents(events);
    const items = buildTranscript(events, fold, { status: "done", task_text: "QC" });

    expect(types(items)).toEqual(["user", "agent", "assistant", "completion"]);
    expect(fold.analysis).toBe(true);
  });
});

describe("buildTranscript — delegated runs", () => {
  const task =
    "Собери по литературе, какие гены дифференциально экспрессируются при холодовом стрессе у пшеницы, и укажи источники";

  function chainStep(items: TranscriptItem[]) {
    const agent = items[0];
    if (agent?.type !== "agent") throw new Error("expected an agent chain");
    return agent.steps[0];
  }

  it("reads the subagent facts a delegated step reports", () => {
    const events = [
      ev(
        1,
        "tool_started",
        { call_id: "c1", tool: "delegate", arguments: { task, mode: "research" } },
        T0,
      ),
      ev(
        2,
        "agent_step",
        {
          call_id: "c1",
          tool: "delegate",
          outcome: "ok",
          arguments: { task, mode: "research" },
          delegate: {
            delegate_id: "research-1a2b3c4d5e6f",
            mode: "research",
            steps: 4,
            resumable: true,
            partial: false,
            stop: "final",
          },
        },
        T1,
      ),
    ];
    const step = chainStep(buildTranscript(events, foldEvents(events), { status: "running" }));

    expect(step?.tool).toBe("delegate");
    expect(step?.delegate).toEqual({
      delegateId: "research-1a2b3c4d5e6f",
      mode: "research",
      steps: 4,
      resumable: true,
      partial: false,
      stop: "final",
    });
    // The card shows the task from its beginning, so the whole text survives.
    expect(step?.arguments?.task).toBe(task);
  });

  it("keeps the mode while the child runs and settles the partial stop", () => {
    const started = [
      ev(
        1,
        "tool_started",
        { call_id: "c1", tool: "delegate", arguments: { task, mode: "recon" } },
        T0,
      ),
    ];
    const running = chainStep(buildTranscript(started, foldEvents(started), { status: "running" }));
    expect(running?.delegate).toBeNull();
    expect(running?.arguments?.mode).toBe("recon");
    expect(running?.status).toBe("running");

    const settled = [
      ...started,
      ev(
        2,
        "agent_step",
        {
          call_id: "c1",
          tool: "delegate",
          outcome: "error",
          arguments: { task, mode: "recon" },
          delegate: { partial: true, steps: 2, stop: "budget", mode: "recon" },
        },
        T1,
      ),
    ];
    const step = chainStep(buildTranscript(settled, foldEvents(settled), { status: "running" }));
    expect(step?.status).toBe("error");
    expect(step?.delegate).toMatchObject({ partial: true, steps: 2, stop: "budget" });
  });

  it("leaves an ordinary tool call without subagent facts", () => {
    const events = [ev(1, "agent_step", { tool: "read_file", outcome: "ok" }, T0)];
    const step = chainStep(buildTranscript(events, foldEvents(events), { status: "running" }));
    expect(step?.delegate).toBeNull();
  });
});

describe("buildTranscript — authoritative status wins over a done frame", () => {
  const journal = () => [
    ev(1, "stage", { node: "plan" }, T0),
    ev(2, "verdict", { verdict: "supported" }, T1),
    ev(3, "done", { status: "done", analysis: true }, T2),
  ];

  it("does not render a completion or verdict for a running session with a done frame", () => {
    const events = journal();
    const items = buildTranscript(events, foldEvents(events), { status: "running" });
    expect(types(items)).toEqual(["stage"]);
    expect(items.some((item) => item.type === "completion")).toBe(false);
    expect(items.some((item) => item.type === "verdict")).toBe(false);
    // The last ledger row is still the live one — status did not flip to done.
    expect(group(items).active).toBe(true);
    expect(group(items).status).toBe("running");
  });

  it("does not finish a paused session from a done frame", () => {
    const events = [ev(1, "stage", { node: "plan" }, T0), ev(2, "done", { status: "done" }, T1)];
    const items = buildTranscript(events, foldEvents(events), { status: "paused" });
    expect(types(items)).toEqual(["stage"]);
    expect(group(items).active).toBe(true);
    expect(group(items).statusLabel).toBe("выполняется");
  });

  it("keeps the completion and verdict of a genuinely terminal session", () => {
    const events = journal();
    const items = buildTranscript(events, foldEvents(events), {
      status: "done",
      created_at: T0,
      updated_at: T2,
    });
    expect(types(items)).toEqual(["stage", "verdict", "completion"]);
    expect(group(items).active).toBe(false);
    expect(items.at(-1)).toMatchObject({
      type: "completion",
      status: "done",
      verdict: "supported",
    });
  });

  it("still trusts a terminal verdict carried by a frame when the summary lags", () => {
    for (const status of ["cancelled", "refused", "failed"] as const) {
      const events = [ev(1, "done", { status, analysis: true }, T1)];
      const items = buildTranscript(events, foldEvents(events), { status: "running" });
      expect(items[0], status).toMatchObject({ type: "completion", status });
    }
  });
});

describe("defaultExpanded", () => {
  function stage(overrides: Partial<StageGroupItem> = {}): StageGroupItem {
    return {
      type: "stage",
      id: "stage-1",
      key: "stage:plan",
      label: "План",
      node: "plan",
      status: "done",
      statusLabel: "готово",
      durationSeconds: null,
      durationLabel: null,
      stepCount: 1,
      stepsLabel: "1 шаг",
      steps: [],
      active: false,
      ...overrides,
    };
  }

  function agent(overrides: Partial<AgentItem> = {}): AgentItem {
    return {
      type: "agent",
      id: "agent-1",
      label: "Агент",
      status: "done",
      statusLabel: "готово",
      durationSeconds: null,
      durationLabel: null,
      stepCount: 2,
      stepsLabel: "2 шага",
      steps: [],
      active: false,
      ...overrides,
    };
  }

  it("collapses a finished agent chain even when it is the last chain", () => {
    expect(defaultExpanded(agent(), "agent-1", true)).toBe(false);
  });

  it("collapses the last completed stage of a finished session", () => {
    expect(defaultExpanded(stage(), "stage-1", true)).toBe(false);
  });

  it("keeps an active chain and an errored chain open", () => {
    expect(defaultExpanded(agent({ active: true }), "other", true)).toBe(true);
    expect(defaultExpanded(stage({ status: "error" }), "other", true)).toBe(true);
  });

  it("opens the last chain or stage while the session still runs", () => {
    expect(defaultExpanded(agent(), "agent-1", false)).toBe(true);
    expect(defaultExpanded(stage(), "stage-1", false)).toBe(true);
  });

  it("keeps an earlier finished chain collapsed while the session runs", () => {
    expect(defaultExpanded(agent(), "agent-2", false)).toBe(false);
  });
});
