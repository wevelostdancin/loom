import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { AgentItem, AgentStep } from "../../lib/transcript/group";
import { AgentChain } from "./AgentChain";

function step(overrides: Partial<AgentStep> = {}): AgentStep {
  return {
    type: "agent-step",
    id: "step-1",
    seq: 1,
    at: null,
    clock: null,
    durationSeconds: null,
    durationLabel: null,
    tool: "bash",
    label: "Команда",
    thought: "",
    thinking: "",
    args: "",
    arguments: null,
    observation: "",
    artifacts: [],
    delegate: null,
    status: "done",
    statusLabel: "готово",
    ...overrides,
  };
}

function chain(steps: AgentStep[]): AgentItem {
  return {
    type: "agent",
    id: "agent-1",
    label: "Агент",
    status: "done",
    statusLabel: "готово",
    durationSeconds: null,
    durationLabel: null,
    stepCount: steps.length,
    stepsLabel: `${steps.length} шага`,
    steps,
    active: false,
  };
}

function render(item: AgentItem): string {
  return renderToStaticMarkup(
    createElement(AgentChain, {
      item,
      expanded: true,
      onToggle: () => undefined,
      sessionId: "session-1",
    }),
  );
}

describe("agent chain figures and notebook code", () => {
  it("serves a workspace plot through the workspace route", () => {
    const html = render(
      chain([
        step({
          tool: "run_python",
          // A plot, and a figure the agent filed in a runs/ directory of its own:
          // the workspace holds it, so the prefix alone must not pick the route.
          artifacts: ["plots/plot-1.png", "runs/plot.png", "runs/data.csv"],
        }),
      ]),
    );
    expect(html).toContain("/sessions/session-1/workspace/plots/plot-1.png");
    expect(html).toContain("/sessions/session-1/workspace/runs/plot.png");
    expect(html).toContain("Графики шага");
    expect(html).not.toContain("runs/data.csv");
  });

  it("keeps an artifact under this session's run directory on the artifacts route", () => {
    const html = render(
      chain([step({ tool: "read_file", artifacts: ["runs/session-1/notebooks/plot.png"] })]),
    );
    expect(html).toContain("/sessions/session-1/artifacts/runs/session-1/notebooks/plot.png");
  });

  it("draws a delegated run as a subagent card, not a slug row", () => {
    const task =
      "Собери по литературе, какие гены дифференциально экспрессируются при холодовом стрессе у пшеницы, и укажи источники";
    const html = render(
      chain([
        step({
          tool: "delegate",
          label: "delegate",
          arguments: { task, mode: "research" },
          delegate: {
            delegateId: "research-1a2b3c4d5e6f",
            mode: "research",
            steps: 3,
            resumable: true,
            partial: true,
            stop: "budget",
          },
        }),
      ]),
    );

    // The card names the envelope, the child's work and the partial stop.
    expect(html).toContain("Подагент");
    expect(html).toContain("research");
    expect(html).toContain("3 шага");
    expect(html).toContain("частично");
    expect(html).toContain("бюджет исчерпан");
    // The task reads from its beginning, not from its clipped tail.
    expect(html).toContain("Собери по литературе");
    // The continuation id travels with its hint.
    expect(html).toContain("research-1a2b3c4d5e6f");
    expect(html).toContain("continue_id");
    expect(html).toContain("продолжить: delegate(continue_id=…)");
    // The generic tool row (the "delegate" slug) is gone.
    expect(html).not.toContain(">delegate<");
  });

  it("does not offer a continuation a recon run cannot honour", () => {
    const html = render(
      chain([
        step({
          tool: "delegate",
          label: "delegate",
          arguments: { task: "inspect /data", mode: "recon" },
          delegate: {
            delegateId: "recon-1a2b3c4d5e6f",
            mode: "recon",
            steps: 2,
            resumable: null,
            partial: false,
            stop: "final",
          },
        }),
      ]),
    );

    expect(html).toContain("Подагент");
    expect(html).toContain("id подагента");
    expect(html).not.toContain("continue_id");
  });

  it("previews the source of a notebook_edit cell", () => {
    const html = render(
      chain([
        step({
          tool: "notebook_edit",
          label: "notebook_edit",
          arguments: { path: "analysis.ipynb", op: "replace", source: "print('cell')" },
        }),
      ]),
    );
    expect(html).toContain("Код ячейки");
    expect(html).toContain("print(");
  });
});
