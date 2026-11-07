import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { HitlCard } from "./HitlCard";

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

  it("shows the plan text instead of a key-value grid", () => {
    const html = render({
      type: "plan",
      content: { plan: "1. qc-fastq\n2. rnaseq-de-rice" },
    });

    expect(html).toContain("1. qc-fastq");
    expect(html).toContain("2. rnaseq-de-rice");
  });
});
