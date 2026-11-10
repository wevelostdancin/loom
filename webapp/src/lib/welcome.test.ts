import { describe, expect, it } from "vitest";

import { WELCOME_MODES, WELCOME_SUB, WELCOME_TITLE } from "./welcome";

describe("welcome screen", () => {
  it("offers Auto first and Explore second as quick presets (spec §3.1)", () => {
    expect(WELCOME_MODES.map((item) => item.key)).toEqual(["auto", "explore"]);
    expect(WELCOME_MODES.map((item) => item.label)).toEqual(["Auto", "Explore"]);
  });

  it("says what each preset opens", () => {
    expect(WELCOME_MODES[0]?.hint).toBe("Чат: агент выполняет задачи самостоятельно");
    expect(WELCOME_MODES[1]?.hint).toBe("Исследовательская экосистема Loom Explore");
  });

  it("opens on the composer, not on a mode chooser", () => {
    // The composer is already on screen; the title asks the task, and the copy
    // explains what happens without naming a mode the user must pick first.
    expect(WELCOME_TITLE).toBe("Что проанализируем?");
    expect(WELCOME_SUB).toContain("папку с данными");
    expect(WELCOME_SUB).not.toContain("С чего начнём");
  });
});
