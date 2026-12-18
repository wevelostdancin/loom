import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import {
  HITL_HINT,
  HITL_LABEL,
  HITL_PROFILES,
  MODE_FULL_LABEL,
  MODE_HINT,
  MODE_LABEL,
  hitlOf,
  modeOf,
} from "./mode";

/** Every line the run surfaces render as copy (spec §3.3). */
function runCopy(): string[] {
  return [
    ...Object.values(MODE_LABEL),
    ...Object.values(MODE_FULL_LABEL),
    ...Object.values(MODE_HINT),
    ...Object.values(HITL_LABEL),
    ...Object.values(HITL_HINT),
  ];
}

describe("run trust labels", () => {
  it("speaks about trust, not about pipeline modes (spec §3.3)", () => {
    expect(MODE_LABEL).toEqual({ reproduce: "Авторитетно", explore: "Без вердикта" });
    expect(MODE_FULL_LABEL).toEqual({ reproduce: "Авторитетно", explore: "Без вердикта" });
  });

  it("rewrites the hints in the same terms", () => {
    expect(MODE_HINT).toEqual({
      reproduce: "Вердикт и RO-Crate авторитетны.",
      explore: "Сравнивать не с чем, verdict не заявляется.",
    });
  });

  it("never says Explore in the run copy", () => {
    for (const line of runCopy()) expect(line).not.toMatch(/explore/i);
  });

  it("maps an unknown or missing run mode to explore (no verdict)", () => {
    expect(modeOf("reproduce")).toBe("reproduce");
    expect(modeOf("explore")).toBe("explore");
    expect(modeOf(null)).toBe("explore");
  });
});

describe("run copy sources", () => {
  const FILES = ["components/Header.tsx", "components/InspectorPanel.tsx", "views/ReportView.tsx"];
  const stripComments = (source: string): string =>
    source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/.*$/gm, "");

  it("renders trust copy from lib/mode, never from hardcoded mode names", () => {
    for (const file of FILES) {
      const source = stripComments(readFileSync(new URL(`../${file}`, import.meta.url), "utf8"));
      expect(source, file).not.toMatch(/["'`](?:Reproduce|Explore)["'`]/);
    }
  });
});

describe("hitl toggle", () => {
  it("offers smart (default) and manual, in that order", () => {
    expect(HITL_PROFILES).toEqual(["smart", "manual"]);
    expect(HITL_LABEL).toEqual({ smart: "Сам", manual: "По шагам" });
    expect(HITL_HINT.smart).toMatch(/сам/i);
    expect(HITL_HINT.manual).toMatch(/шаг/i);
  });

  it("defaults to smart for a missing or unknown profile", () => {
    expect(hitlOf("manual")).toBe("manual");
    expect(hitlOf("smart")).toBe("smart");
    expect(hitlOf(null)).toBe("smart");
    expect(hitlOf(undefined)).toBe("smart");
    // The removed free profile reads as the smart default.
    expect(hitlOf("free")).toBe("smart");
  });
});
