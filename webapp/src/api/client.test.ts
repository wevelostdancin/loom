import { describe, expect, it } from "vitest";

import { artifactPath } from "./client";

describe("artifactPath", () => {
  it("serves a workspace row through the workspace route", () => {
    // The agent may create a runs/ directory of its own: the key prefix alone
    // must not send a workspace file to the artifact route, which only knows
    // the registered keys under runs/{session_id}/ and answers 404 for the rest.
    expect(artifactPath("s1", "runs/plot.png", "workspace")).toBe(
      "/sessions/s1/workspace/runs/plot.png",
    );
    expect(artifactPath("s1", "plots/plot-1.png", "workspace")).toBe(
      "/sessions/s1/workspace/plots/plot-1.png",
    );
  });

  it("serves a registered artifact through the artifact route", () => {
    expect(artifactPath("s1", "runs/s1/report.md", "report")).toBe(
      "/sessions/s1/artifacts/runs/s1/report.md",
    );
  });

  it("falls back to this session's run directory when no kind is given", () => {
    expect(artifactPath("s1", "runs/s1/notebooks/x.ipynb")).toBe(
      "/sessions/s1/artifacts/runs/s1/notebooks/x.ipynb",
    );
    // Another session's run directory is not an artifact key: it is a folder
    // the agent made in its own workspace.
    expect(artifactPath("s1", "runs/other/plot.png")).toBe(
      "/sessions/s1/workspace/runs/other/plot.png",
    );
  });

  it("encodes every segment and keeps the separators", () => {
    expect(artifactPath("s1", "plots/a b.png", "workspace")).toBe(
      "/sessions/s1/workspace/plots/a%20b.png",
    );
  });
});
