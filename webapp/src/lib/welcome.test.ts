import { describe, expect, it } from "vitest";

import { WELCOME_SUB, WELCOME_TITLE } from "./welcome";

describe("welcome screen", () => {
  it("opens on the composer, not on a mode chooser", () => {
    // The composer is already on screen; the title asks the task, and the copy
    // explains what happens without naming a mode the user must pick first.
    expect(WELCOME_TITLE).toBe("Что проанализируем?");
    expect(WELCOME_SUB).toContain("папку с данными");
    expect(WELCOME_SUB).not.toContain("С чего начнём");
  });
});
