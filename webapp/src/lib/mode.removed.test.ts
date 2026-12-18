import { describe, expect, it } from "vitest";

import * as mode from "./mode";

describe("Explore agent mode removal", () => {
  it("exports no agent-mode helpers or research tabs", () => {
    for (const name of [
      "AGENT_MODES",
      "AGENT_MODE_LABEL",
      "AGENT_MODE_HINT",
      "agentModeOf",
      "isExploreSession",
      "tabForSession",
      "EXPLORE_TAB_KEYS",
      "agentModeRequest",
    ]) {
      expect(name in mode, name).toBe(false);
    }
  });
});
