import { describe, expect, it } from "vitest";

import type { SessionEvent } from "../api/types";
import { appendEvents, foldEvents, GATE_NODES, shortcutEdges } from "./events";

function event(seq: number, kind: string, payload: Record<string, unknown> = {}): SessionEvent {
  return { seq, kind, payload, created_at: null };
}

describe("foldEvents", () => {
  it("starts with the full static topology and every node idle", () => {
    const fold = foldEvents([]);
    expect(fold.graph.nodes).toHaveLength(12);
    expect(fold.graph.nodes.every((node) => node.status === "idle")).toBe(true);
    expect(fold.graph.edges).toHaveLength(17);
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

  it("links every edge to a known node and keeps forward edges top-down", () => {
    const fold = foldEvents([]);
    const byId = new Map(fold.graph.nodes.map((node) => [node.id, node]));
    for (const edge of fold.graph.edges) {
      expect(byId.has(edge.source), edge.source).toBe(true);
      expect(byId.has(edge.target), edge.target).toBe(true);
      const source = byId.get(edge.source);
      const target = byId.get(edge.target);
      if (edge.kind === "forward") {
        expect(target?.layer, `${edge.source} -> ${edge.target}`).toBeGreaterThan(
          source?.layer ?? Infinity,
        );
      } else {
        expect(target?.layer, `${edge.source} -> ${edge.target}`).toBeLessThan(
          source?.layer ?? -Infinity,
        );
      }
    }
  });

  it("pins the exact static edge set", () => {
    const pairs = foldEvents([]).graph.edges.map(
      (edge) => `${edge.source}->${edge.target}:${edge.kind}`,
    );
    expect(pairs).toEqual([
      "select_pipeline->approve_pipeline_choice:forward",
      "approve_pipeline_choice->plan:forward",
      "approve_pipeline_choice->select_pipeline:reject",
      "plan->approve_plan:forward",
      "approve_plan->prepare_params:forward",
      "approve_plan->plan:reject",
      "prepare_params->approve_params:forward",
      "approve_params->run_pipeline:forward",
      "approve_params->prepare_params:reject",
      "run_pipeline->generate:forward",
      "run_pipeline->manual_review:forward",
      "manual_review->generate:forward",
      "generate->execute:forward",
      "generate->interpret:forward",
      "execute->generate:reject",
      "interpret->approve_conclusion:forward",
      "approve_conclusion->interpret:reject",
    ]);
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
    const content = { candidates: ["rnaseq-de-rice", "ampliseq-16s-soil"] };
    const fold = foldEvents([event(3, "hitl_pending", { type: "pipeline_choice", content })]);
    const gate = fold.graph.nodes.find((node) => node.id === GATE_NODES.pipeline_choice);
    expect(gate?.status).toBe("waiting_hitl");
    expect(fold.pending?.type).toBe("pipeline_choice");
    expect(fold.pending?.content).toEqual(content);
  });

  it("prefers the authoritative pending gate over a stale event", () => {
    const fold = foldEvents([event(3, "hitl_pending", { type: "plan" })], {
      type: "params",
      content: null,
    });
    expect(fold.pending?.type).toBe("params");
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
    expect(
      fold.graph.edges.some((edge) => edge.source === "run_pipeline" && edge.target === "FASTQC"),
    ).toBe(true);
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
        type: "pipeline_choice",
        interaction_type: "choice",
        content: { candidates: ["bacass"] },
      }),
    ]);
    expect(fold.pending?.type).toBe("pipeline_choice");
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

describe("shortcutEdges", () => {
  it("links the reached stages of an agent-only run that skipped declared gates", () => {
    const fold = foldEvents([
      event(1, "stage", { node: "select_pipeline" }),
      event(2, "agent_step", { node: "generate" }),
      event(3, "stage", { node: "interpret" }),
      event(4, "stage", { node: "approve_conclusion" }),
    ]);
    expect(shortcutEdges(fold.graph)).toEqual([
      { source: "select_pipeline", target: "generate", kind: "forward" },
    ]);
  });

  it("adds no bypass when a reached stage already declares its continuation", () => {
    const fold = foldEvents([
      event(1, "stage", { node: "run_pipeline" }),
      event(2, "stage", { node: "generate" }),
      event(3, "stage", { node: "execute" }),
      event(4, "stage", { node: "interpret" }),
    ]);
    // execute has a declared reject edge back to the reached generate, so
    // execute->interpret is a branch artefact, not a real bypass.
    expect(shortcutEdges(fold.graph)).toEqual([]);
  });

  it("returns nothing while every stage is idle", () => {
    expect(shortcutEdges(foldEvents([]).graph)).toEqual([]);
  });
});

describe("appendEvents", () => {
  it("is equivalent to folding the concatenation", () => {
    const first = [event(1, "stage", { node: "select_pipeline" })];
    const second = [event(2, "hitl_pending", { type: "pipeline_choice" })];
    const appended = appendEvents(first, second);
    expect(appended).toEqual(foldEvents([...first, ...second]));
  });
});
