import { describe, expect, it } from "vitest";

import { WELCOME_MODES, WELCOME_SUB, WELCOME_TITLE } from "./welcome";

describe("welcome mode chooser", () => {
  it("offers Auto first and Explore second (spec §3.1)", () => {
    expect(WELCOME_MODES.map((item) => item.key)).toEqual(["auto", "explore"]);
    expect(WELCOME_MODES.map((item) => item.label)).toEqual(["Auto", "Explore"]);
  });

  it("says what each card opens", () => {
    expect(WELCOME_MODES[0]?.hint).toBe("Чат: агент выполняет задачи самостоятельно");
    expect(WELCOME_MODES[1]?.hint).toBe("Исследовательская экосистема Loom Explore");
  });

  it("names the choice in one line", () => {
    expect(WELCOME_TITLE).toBe("С чего начнём?");
    expect(WELCOME_SUB).toContain("Auto");
    expect(WELCOME_SUB).toContain("Explore");
  });
});
