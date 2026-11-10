import { describe, expect, it } from "vitest";

import {
  AGENT_MODES,
  AGENT_MODE_HINT,
  AGENT_MODE_LABEL,
  HITL_HINT,
  HITL_LABEL,
  HITL_PROFILES,
  MODE_FULL_LABEL,
  MODE_HINT,
  MODE_LABEL,
  agentModeOf,
  agentModeRequest,
  hitlOf,
  isExploreSession,
} from "./mode";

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
    const copy = [...Object.values(MODE_LABEL), ...Object.values(MODE_FULL_LABEL)];
    const hints = Object.values(MODE_HINT);
    for (const line of [...copy, ...hints]) expect(line).not.toMatch(/explore/i);
  });
});

describe("agent modes", () => {
  it("drops manual: the toggle owns step confirmation now (spec §3.2)", () => {
    expect(AGENT_MODES).toEqual(["auto", "explore"]);
    expect(Object.keys(AGENT_MODE_LABEL)).toEqual(["auto", "explore"]);
    expect(Object.keys(AGENT_MODE_HINT)).toEqual(["auto", "explore"]);
  });

  it("reads a legacy manual session as auto without a data migration", () => {
    expect(agentModeOf("manual")).toBe("auto");
    expect(agentModeOf("auto")).toBe("auto");
    expect(agentModeOf("explore")).toBe("explore");
    expect(agentModeOf(null)).toBe("auto");
    expect(agentModeOf("something-new")).toBe("auto");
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
    // The free profile of an Explore session is not a toggle value.
    expect(hitlOf("free")).toBe("smart");
  });

  it("sends manual as the legacy agent_mode alias (spec §3.4)", () => {
    expect(agentModeRequest("auto", "smart")).toBe("auto");
    expect(agentModeRequest("auto", "manual")).toBe("manual");
    expect(agentModeRequest(undefined, "manual")).toBe("manual");
    expect(agentModeRequest(undefined, undefined)).toBe("auto");
    // An Explore session keeps its own profile: the toggle does not apply.
    expect(agentModeRequest("explore", "manual")).toBe("explore");
  });
});

describe("explore sessions", () => {
  it("recognises an Explore session and nothing else", () => {
    expect(isExploreSession({ agent_mode: "explore" })).toBe(true);
    expect(isExploreSession({ agent_mode: "auto" })).toBe(false);
    expect(isExploreSession({ agent_mode: "manual" })).toBe(false);
    expect(isExploreSession({ agent_mode: null })).toBe(false);
    expect(isExploreSession(null)).toBe(false);
  });
});
