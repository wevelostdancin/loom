import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { HitlCard, needsArming } from "./HitlCard";

function render(pending: { type: string; content: unknown }): string {
  return renderToStaticMarkup(
    createElement(HitlCard, {
      pending,
      busy: false,
      onApprove: () => {},
      onReject: () => {},
    }),
  );
}

describe("HitlCard gate preview", () => {
  it("shows the exact command and its risk for an effect approval", () => {
    const html = render({
      type: "effect_approval",
      content: {
        tool: "bash",
        arguments: { command: "mkdir build && echo ok" },
        risk: "high",
        findings: ["shell requires approval"],
      },
    });

    expect(html).toContain("mkdir build &amp;&amp; echo ok");
    expect(html).toContain("высокий риск");
    expect(html).toContain("shell requires approval");
  });

  it("shows the path for a file-writing approval", () => {
    const html = render({
      type: "effect_approval",
      content: { tool: "write_file", arguments: { path: "notes/a.txt" }, risk: "medium" },
    });

    expect(html).toContain("notes/a.txt");
    expect(html).toContain("средний риск");
  });
});

describe("needsArming", () => {
  const gate = (type: string) => ({ type, content: null, created_at: null });

  it("requires a confirming press only where the decision cannot be undone", () => {
    for (const type of ["effect_approval", "verified_without_exit_code", "interrupted_run"]) {
      expect(needsArming(gate(type)), type).toBe(true);
    }
  });

  it("keeps the one-press shortcut for a review that can be answered again", () => {
    for (const type of ["manual_review", "qc_gate", "admission", "agent_step", "agent_question"]) {
      expect(needsArming(gate(type)), type).toBe(false);
    }
  });

  it("marks the two-press hint on the card", () => {
    const html = render({
      type: "effect_approval",
      content: { tool: "bash", arguments: { command: "rm -rf runs/x" }, risk: "high" },
    });
    expect(html).toContain("2 нажатия");
  });
});

describe("HitlCard irreversible pointer guards", () => {
  const gate = {
    type: "effect_approval",
    interaction_type: "approval",
    content: { tool: "bash", arguments: { command: "rm -rf runs/x" }, risk: "high" },
  };

  it("marks the approve button as arming so a click must be confirmed", () => {
    const html = render(gate);
    expect(html).toContain('data-arming="true"');
    // The keyboard hint stays intact — the same armed state serves both paths.
    expect(html).toContain("2 нажатия");
    expect(html).toContain('aria-keyshortcuts="Y"');
  });

  it("keeps a reversible gate's approve single-shot", () => {
    const html = render({ type: "manual_review", content: {} });
    expect(html).not.toContain('data-arming="true"');
    expect(html).not.toContain("2 нажатия");
  });

  it("puts the session-wide grant behind an explicit confirmation dialog", () => {
    const html = render(gate);
    expect(html).toContain("На сессию");
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html).toContain('aria-expanded="false"');
    // Closed on first paint: the operator must ask for it explicitly.
    expect(html).not.toContain('role="alertdialog"');
  });

  it("does not offer a session grant where the server cannot accept one", () => {
    const html = render({
      type: "effect_approval",
      content: { tool: "bash", choices: ["once", "deny"] },
    });
    expect(html).not.toContain("На сессию");
  });
});
