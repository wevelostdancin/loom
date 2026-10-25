import { describe, expect, it } from "vitest";

import { parseReportOutline } from "./reportOutline";

describe("parseReportOutline", () => {
  it("returns no sections for an empty report", () => {
    expect(parseReportOutline("")).toEqual([]);
    expect(parseReportOutline("   \n")).toEqual([]);
  });

  it("skips fenced code blocks", () => {
    const source = ["# Report", "", "```sh", "## not a heading", "```", "", "## Real", "body"].join(
      "\n",
    );
    expect(parseReportOutline(source).map((section) => section.text)).toEqual(["Report", "Real"]);
  });

  it("numbers lines from the source and keeps the raw markdown", () => {
    const sections = parseReportOutline("# Title\n\n## Summary\n\n| a | b |\n\n## Next\nx");
    expect(sections).toHaveLength(3);
    const summary = sections[1];
    expect(summary?.id).toBe("report-section-2");
    expect(summary?.line).toBe(3);
    expect(summary?.endLine).toBe(6);
    expect(summary?.markdown).toContain("| a | b |");
  });

  it("stops a parent section at the next heading of the same level", () => {
    const sections = parseReportOutline("## A\n### A1\ntext\n## B\nend");
    expect(sections.map((section) => [section.text, section.endLine])).toEqual([
      ["A", 3],
      ["A1", 3],
      ["B", 5],
    ]);
  });

  it("ignores indented code, blockquotes and setext headings", () => {
    const source = ["    ## code", "> ## quote", "Setext", "---", "## Real"].join("\n");
    expect(parseReportOutline(source).map((section) => section.text)).toEqual(["Real"]);
  });

  it("strips an optional closing hash sequence", () => {
    expect(parseReportOutline("## Summary ##").map((section) => section.text)).toEqual(["Summary"]);
  });
});
