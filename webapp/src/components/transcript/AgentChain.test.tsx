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
