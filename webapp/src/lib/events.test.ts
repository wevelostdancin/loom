import { describe, expect, it } from "vitest";

import { EVENT_KINDS, type SessionEvent } from "../api/types";
import { appendEvents, foldEvents, GATE_NODES, settlesDraft, type AnswerDelta } from "./events";

function event(seq: number, kind: string, payload: Record<string, unknown> = {}): SessionEvent {
  return { seq, kind, payload, created_at: null };
}

describe("foldEvents", () => {
  it("builds the macro plan from plan_compiled and moves its rows", () => {
    const fold = foldEvents([
      event(1, "plan_compiled", {
        plan_id: "plan-abc",
        revision: 1,
        steps: [
          { id: "qc", pipeline: "qc-fastq", kind: "pipeline", needs: [] },
          { id: "rna", pipeline: "rnaseq-de-rice", kind: "pipeline", needs: ["qc"] },
        ],
      }),
      event(2, "pipeline_progress", {
        step: "qc",
        status: "ok",
        completed_steps: 1,
        total_steps: 2,
      }),
      event(3, "pipeline_progress", { step: "rna", status: "running" }),
    ]);

    expect(fold.plan?.map((step) => step.id)).toEqual(["qc", "rna"]);
    expect(fold.plan?.map((step) => step.status)).toEqual(["done", "running"]);
    expect(fold.plan?.[1]?.needs).toEqual(["qc"]);
  });

  it("draws no macro plan before the server publishes one", () => {
    const fold = foldEvents([event(1, "pipeline_progress", { step: "qc", status: "ok" })]);

    expect(fold.plan).toBeNull();
  });
  it("starts with the full static topology and every node idle", () => {
    const fold = foldEvents([]);
    // Nine nodes: the run's stages and the two pauses that remain (QC and
    // recovery). The plan/params/conclusion gates are not HITL any more.
    expect(fold.graph.nodes).toHaveLength(9);
    expect(fold.graph.nodes.every((node) => node.status === "idle")).toBe(true);
    expect(fold.pending).toBeNull();
    expect(fold.finished).toBe(false);
    expect(fold.progress).toBeNull();
  });

  it("keeps the last chain percent as the real progress (S6a)", () => {
    const fold = foldEvents([
      event(1, "pipeline_progress", {
        step: "trim",
        status: "ok",
        completed_steps: 1,
        total_steps: 2,
        percent: 50,
      }),
      event(2, "pipeline_progress", {
        step: "qc",
        status: "ok",
        completed_steps: 2,
        total_steps: 2,
        percent: 100,
      }),
    ]);
    expect(fold.progress).toBe(100);
    const log = fold.log.map((entry) => entry.text);
    expect(log[0]).toContain("trim");
    expect(log[0]).toContain("50%");
    expect(fold.log[0]?.tone).toBe("success");
  });

  it("does not fake a percent from process rows or a bad value", () => {
    expect(
      foldEvents([event(1, "pipeline_progress", { process: "FASTQC", status: "running" })])
        .progress,
    ).toBeNull();
    expect(
      foldEvents([
        event(1, "pipeline_progress", { process: "FASTQC", status: "completed" }),
        event(2, "pipeline_progress", { step: "a", percent: 50 }),
      ]).progress,
    ).toBe(50);
    // Out-of-range values are clamped, never trusted verbatim.
    expect(foldEvents([event(1, "pipeline_progress", { step: "a", percent: 250 })]).progress).toBe(
      100,
    );
  });

  it("marks the previous stage done when the next stage starts", () => {
    const fold = foldEvents([
      event(1, "stage", { node: "select_pipeline" }),
      event(2, "agent_step", { node: "plan", mode: "plan" }),
    ]);
    const byId = new Map(fold.graph.nodes.map((node) => [node.id, node.status]));
    expect(byId.get("select_pipeline")).toBe("done");
    expect(byId.get("plan")).toBe("running");
  });

  it("maps a HITL type to its gate node and keeps the content", () => {
    const content = { verdict: "warn", metrics: [] };
    const fold = foldEvents([event(3, "hitl_pending", { type: "qc_gate", content })]);
    const gate = fold.graph.nodes.find((node) => node.id === GATE_NODES.qc_gate);
    expect(gate?.status).toBe("waiting_hitl");
    expect(fold.pending?.type).toBe("qc_gate");
    expect(fold.pending?.content).toEqual(content);
  });

  it("demotes a gate node when the authoritative snapshot has no gate", () => {
    const fold = foldEvents([event(1, "hitl_pending", { type: "qc_gate" })], null);

    expect(fold.pending).toBeNull();
    expect(fold.graph.nodes.every((node) => node.status !== "waiting_hitl")).toBe(true);
  });

  it("clears the gate and the graph when the gate is resolved", () => {
    const fold = foldEvents([
      event(1, "hitl_pending", { type: "effect_approval", content: { tool: "download" } }),
      event(2, "hitl_resolved", { decision: "approve" }),
    ]);

    expect(fold.pending).toBeNull();
    expect(fold.graph.nodes.every((node) => node.status !== "waiting_hitl")).toBe(true);
  });

  it("prefers the authoritative pending gate over a stale event", () => {
    const fold = foldEvents([event(3, "hitl_pending", { type: "manual_review" })], {
      type: "interrupted_run",
      content: null,
    });
    expect(fold.pending?.type).toBe("interrupted_run");
  });

  it("keeps a live gate when the snapshot is older than the journal", () => {
    const events = [event(1, "hitl_pending", { type: "qc_gate", content: {} })];
    // The detail was fetched at seq 0; the gate event landed after it. The
    // empty snapshot must not demote the gate the journal already shows.
    const fold = foldEvents(events, null, 0);
    expect(fold.pending?.type).toBe("qc_gate");
    expect(fold.graph.nodes.find((node) => node.id === GATE_NODES.qc_gate)?.status).toBe(
      "waiting_hitl",
    );
  });

  it("lets a snapshot at least as new as the journal settle the gate", () => {
    const events = [event(1, "hitl_pending", { type: "qc_gate", content: {} })];
    const fold = foldEvents(events, null, 1);
    expect(fold.pending).toBeNull();
    expect(fold.graph.nodes.every((node) => node.status !== "waiting_hitl")).toBe(true);
  });

  it("adds Nextflow processes as subprocess nodes and deduplicates them", () => {
    const fold = foldEvents([
      event(1, "pipeline_progress", { process: "FASTQC", status: "running", tag: "S1" }),
      event(2, "pipeline_progress", { process: "FASTQC", status: "completed", tag: "S1" }),
    ]);
    const subprocesses = fold.graph.nodes.filter((node) => node.kind === "subprocess");
    expect(subprocesses).toHaveLength(1);
    expect(subprocesses[0]?.status).toBe("done");
    expect(subprocesses[0]?.detail).toBe("S1");
    expect(fold.processes[0]).toMatchObject({ process: "FASTQC", status: "completed" });
  });

  it("marks the current node on error and records the message", () => {
    const fold = foldEvents([
      event(1, "stage", { node: "run_pipeline" }),
      event(2, "error", { error: "trace not found" }),
    ]);
    const node = fold.graph.nodes.find((item) => item.id === "run_pipeline");
    expect(node?.status).toBe("error");
    expect(fold.error).toBe("trace not found");
  });

  it("closes reached nodes on verdict and everything on done", () => {
    const verdict = foldEvents([
      event(1, "stage", { node: "interpret" }),
      event(2, "verdict", { verdict: "pass" }),
    ]);
    expect(verdict.verdict?.verdict).toBe("pass");
    expect(verdict.graph.nodes.find((node) => node.id === "interpret")?.status).toBe("done");
    expect(verdict.graph.nodes.find((node) => node.id === "select_pipeline")?.status).toBe("idle");

    const done = foldEvents([
      event(1, "stage", { node: "interpret" }),
      event(2, "done", { status: "done" }),
    ]);
    expect(done.finished).toBe(true);
    expect(done.graph.nodes.find((node) => node.id === "interpret")?.status).toBe("done");
  });

  it("keeps the HITL interaction kind from the event payload", () => {
    const fold = foldEvents([
      event(1, "hitl_pending", {
        type: "admission",
        interaction_type: "choice",
        content: { decision: { action: "ask" } },
      }),
    ]);
    expect(fold.pending?.type).toBe("admission");
    expect(fold.pending?.interaction_type).toBe("choice");
  });

  it("treats a refused done as a neutral terminal, not an error", () => {
    const fold = foldEvents([
      event(1, "stage", { node: "select_pipeline" }),
      event(2, "done", { status: "refused" }),
    ]);
    expect(fold.finished).toBe(true);
    expect(fold.error).toBeNull();
    expect(fold.graph.nodes.find((node) => node.id === "select_pipeline")?.status).toBe("done");
    expect(fold.log.some((entry) => entry.tone === "success" || entry.tone === "error")).toBe(
      false,
    );
  });

  it("builds a transcript log but keeps pipeline progress out of it (noise)", () => {
    const fold = foldEvents([
      event(1, "stage", { node: "plan" }),
      event(2, "pipeline_progress", { process: "STAR", status: "completed" }),
      event(3, "intervention", { strategy: "retry_lower_memory" }),
    ]);
    expect(fold.log.map((entry) => entry.kind)).toContain("pipeline_progress");
    const tones = fold.log.map((entry) => entry.tone);
    expect(tones).toContain("warn");
    expect(fold.log.at(-1)?.text).toContain("retry_lower_memory");
  });

  it("caps the log at 500 entries", () => {
    const events = Array.from({ length: 620 }, (_, index) =>
      event(index + 1, "stage", { node: "plan" }),
    );
    expect(foldEvents(events).log).toHaveLength(500);
  });
});

describe("appendEvents", () => {
  it("is equivalent to folding the concatenation", () => {
    const first = [event(1, "stage", { node: "select_pipeline" })];
    const second = [event(2, "hitl_pending", { type: "manual_review" })];
    const appended = appendEvents(first, second);
    expect(appended).toEqual(foldEvents([...first, ...second]));
  });
});

describe("foldEvents — durable execution contract", () => {
  it("reads the pinned PlanRun progress payload (all five fields)", () => {
    const fold = foldEvents([
      event(1, "pipeline_progress", {
        step: "trim",
        status: "ok",
        completed_steps: 1,
        total_steps: 2,
        percent: 50,
      }),
      event(2, "pipeline_progress", {
        step: "quant",
        status: "skipped",
        completed_steps: 2,
        total_steps: 2,
        percent: 100,
      }),
    ]);
    // The bar follows the server completed/total, not the status word: a
    // skipped step is still a completed step of the plan.
    expect(fold.progress).toBe(100);
    expect(fold.log[0]?.text).toContain("trim");
    expect(fold.log[0]?.text).toContain("ok");
    expect(fold.log[0]?.text).toContain("1/2");
    expect(fold.log[0]?.text).toContain("50%");
    expect(fold.log[1]?.text).toContain("2/2");
    expect(fold.log[1]?.text).toContain("100%");
    // A skipped step is not a success claim.
    expect(fold.log[1]?.tone).toBe("neutral");
  });

  it("does not paint a rejected gate as success", () => {
    const fold = foldEvents([
      event(1, "hitl_pending", { type: "manual_review" }),
      event(2, "hitl_resolved", { decision: "reject" }),
    ]);
    expect(fold.log.find((entry) => entry.kind === "hitl_resolved")?.tone).toBe("warn");

    const approved = foldEvents([
      event(1, "hitl_pending", { type: "manual_review" }),
      event(2, "hitl_resolved", { decision: "approve" }),
    ]);
    expect(approved.log.find((entry) => entry.kind === "hitl_resolved")?.tone).toBe("success");
  });

  it("keeps a warning distinct from success and from error", () => {
    const fold = foldEvents([
      event(1, "warning", {
        code: "exit_code_unknown",
        run_id: "run-1",
        actor: "operator",
        message: "the run was accepted without an exit code",
      }),
      event(2, "done", { status: "done" }),
    ]);
    expect(fold.log[0]?.kind).toBe("warning");
    expect(fold.log[0]?.tone).toBe("warn");
    expect(fold.log[0]?.text).toContain("exit_code_unknown");
    expect(fold.error).toBeNull();
    expect(fold.finished).toBe(true);
  });

  it("narrates a recovery without inventing a failure", () => {
    const fold = foldEvents([
      event(1, "recovery_started", {
        owner: "boot-b",
        boot_id: "boot-b",
        runtime: "agent",
        open_runs: ["run-1"],
      }),
      event(2, "recovery_adopted", { run_ids: ["run-1"], owner: "boot-b" }),
      event(3, "recovery_resumed", { runtime: "agent", open_runs: [] }),
    ]);
    expect(fold.log.map((entry) => entry.kind)).toEqual([
      "recovery_started",
      "recovery_adopted",
      "recovery_resumed",
    ]);
    expect(fold.log[0]?.text).toContain("agent");
    expect(fold.log[0]?.text).not.toBe("recovery_started");
    expect(fold.error).toBeNull();
    expect(fold.finished).toBe(false);
  });

  it("lets hitl_pending own the gate when recovery publishes both", () => {
    const fold = foldEvents([
      event(1, "hitl_pending", {
        type: "interrupted_run",
        interaction_type: "correction",
        content: { run_id: "run-1", liveness: "live" },
      }),
      event(2, "recovery_hitl", { reason: "interrupted_run", run_id: "run-1", liveness: "live" }),
    ]);
    expect(fold.pending?.type).toBe("interrupted_run");
    expect(fold.log.at(-1)?.kind).toBe("recovery_hitl");
  });

  it("labels every published kind instead of echoing the raw slug", () => {
    // A done event is folded into the completion card and never logged.
    for (const kind of EVENT_KINDS.filter((item) => item !== "done")) {
      const fold = foldEvents([event(1, kind, { node: "plan" })]);
      expect(fold.log[0]?.text, kind).not.toBe(kind);
    }
  });

  it("still folds a legacy wait_run/read_logs replay", () => {
    const fold = foldEvents([
      event(1, "agent_step", { node: "run_pipeline", tool: "run_pipeline", outcome: "ok" }),
      event(2, "pipeline_progress", { process: "FASTQC", status: "running", tag: "S1" }),
      event(3, "agent_step", { node: "wait_run", tool: "wait_run", outcome: "ok" }),
      event(4, "agent_step", { node: "read_logs", tool: "read_logs", outcome: "ok" }),
      event(5, "done", { status: "done" }),
    ]);
    expect(fold.log.map((entry) => entry.kind)).toEqual([
      "agent_step",
      "pipeline_progress",
      "agent_step",
      "agent_step",
    ]);
    expect(fold.processes[0]?.process).toBe("FASTQC");
    expect(fold.progress).toBeNull();
    expect(fold.finished).toBe(true);
    expect(fold.error).toBeNull();
  });
});

describe("foldEvents — answer streaming (spec §1.1)", () => {
  it("accumulates answer_delta into the live draft and keeps it out of the log", () => {
    const delta = { text_delta: "Привет" } satisfies AnswerDelta;
    const fold = foldEvents([
      event(1, "answer_delta", delta),
      event(2, "answer_delta", { text_delta: ", мир" }),
    ]);
    expect(fold.answerDraft).toBe("Привет, мир");
    // Chunks stay outside the log: only what settled is a journal fact.
    expect(fold.log).toHaveLength(0);
  });

  it("replaces the draft when the settled message arrives", () => {
    const fold = foldEvents([
      event(1, "answer_delta", { text_delta: "Привет" }),
      event(2, "agent_step", { action: "final", final: "Привет, мир!" }),
    ]);
    expect(fold.answerDraft).toBeNull();
  });

  it("drops the draft when the stream died without a message", () => {
    const fold = foldEvents([
      event(1, "answer_delta", { text_delta: "недоставленный текст" }),
      event(2, "error", { error: "stream failed" }),
      event(3, "done", { status: "failed" }),
    ]);
    expect(fold.answerDraft).toBeNull();
  });

  it("starts a fresh draft for the next answer", () => {
    const fold = foldEvents([
      event(1, "answer_delta", { text_delta: "первый" }),
      event(2, "agent_step", { action: "final", final: "первый ответ" }),
      event(3, "answer_delta", { text_delta: "второй" }),
    ]);
    expect(fold.answerDraft).toBe("второй");
  });
});

describe("settlesDraft", () => {
  it("settles on the answer, the end of the turn and a failure", () => {
    for (const kind of ["assistant", "done", "error"]) {
      expect(settlesDraft(event(1, kind)), kind).toBe(true);
    }
    expect(settlesDraft(event(1, "agent_step", { action: "final", final: "ответ" }))).toBe(true);
  });

  it("keeps the draft alive while the turn is still working", () => {
    const frames = [
      event(1, "tool_started", { call_id: "c1", tool: "bash" }),
      event(2, "agent_step", { call_id: "c1", tool: "bash", outcome: "ok" }),
      event(3, "user_message", { text: "ещё раз" }),
      event(4, "pipeline_progress", { process: "QC", status: "running" }),
    ];
    for (const frame of frames) {
      expect(settlesDraft(frame), frame.kind).toBe(false);
    }
  });
});

describe("foldEvents — live conversation", () => {
  it("keeps the draft across a tool call and clears it on the commentary", () => {
    const streamed = foldEvents([
      event(1, "answer_delta", { text_delta: "Сначала посмотрю" }),
      event(2, "tool_started", { call_id: "c1", tool: "bash" }),
      event(3, "agent_step", { call_id: "c1", tool: "bash", outcome: "ok" }),
    ]);
    expect(streamed.answerDraft).toBe("Сначала посмотрю");

    const settled = foldEvents([
      event(1, "answer_delta", { text_delta: "Сначала посмотрю" }),
      event(2, "tool_started", { call_id: "c1", tool: "bash" }),
      event(3, "assistant", { text: "Сначала посмотрю" }),
    ]);
    expect(settled.answerDraft).toBeNull();
  });

  it("logs the conversation and the tool launch in words", () => {
    const fold = foldEvents([
      event(1, "assistant", { text: "Сначала посмотрю данные" }),
      event(2, "tool_started", { call_id: "c1", tool: "bash" }),
      event(3, "user_message", { text: "продолжай" }),
    ]);
    expect(fold.log.map((entry) => entry.text)).toEqual([
      "ассистент · Сначала посмотрю данные",
      "инструмент · bash",
      "оператор · продолжай",
    ]);
  });
});

describe("foldEvents — background jobs (Task 6)", () => {
  it("opens one row per background bash and closes it with job_done", () => {
    // The real launch shapes (shell.py): the observation announces the id and
    // the summary repeats it next to the command.
    const launch = event(1, "agent_step", {
      node: "bash",
      tool: "bash",
      action: "bash",
      arguments: { command: "sleep 30", background: true },
      observation: "job 7f3a9c21b4e0 started in the background; poll it with read_job",
      summary: "bash: sleep 30 (background job 7f3a9c21b4e0)",
    });
    expect(foldEvents([launch]).jobs).toEqual([
      { id: "7f3a9c21b4e0", command: "sleep 30", status: "running", exitCode: null },
    ]);

    const closed = foldEvents([
      launch,
      event(2, "agent_step", {
        tool: "bash",
        action: "job_done",
        job_id: "7f3a9c21b4e0",
        exit_code: 0,
      }),
    ]);
    expect(closed.jobs).toEqual([
      { id: "7f3a9c21b4e0", command: "sleep 30", status: "done", exitCode: 0 },
    ]);
  });

  it("marks a nonzero exit as failed", () => {
    const fold = foldEvents([
      event(1, "agent_step", {
        tool: "bash",
        action: "bash",
        arguments: { command: "false", background: true },
        observation: "job_id=job-2 started",
      }),
      event(2, "agent_step", { tool: "bash", action: "job_done", job_id: "job-2", exit_code: 2 }),
    ]);
    expect(fold.jobs[0]).toMatchObject({ status: "failed", exitCode: 2 });
  });

  it("keeps ordinary tool calls out of the jobs list", () => {
    const fold = foldEvents([
      // A foreground bash is a step, not a job — even if its output says "job".
      event(1, "agent_step", {
        tool: "bash",
        action: "bash",
        arguments: { command: "echo done" },
        observation: "job abc12345 started in the background",
      }),
      // A read_job result mentioning a job_id does not open a row either.
      event(2, "agent_step", {
        tool: "read_job",
        action: "read_job",
        arguments: { id: "job-9" },
        observation: '{"status": "running", "output_tail": "job_id: job-9"}',
      }),
    ]);
    expect(fold.jobs).toEqual([]);
  });
});
