import { describe, expect, it } from "vitest";

import { quickStartInput, validateTopicInput } from "./ExploreHome";

describe("explore home", () => {
  it("starts a session inside the ecosystem", () => {
    expect(quickStartInput("  Найти статьи по соли  ", "/data/rice", "topic-1")).toEqual({
      taskText: "Найти статьи по соли",
      dataDir: "/data/rice",
      agentMode: "explore",
      topicId: "topic-1",
    });
  });

  it("refuses an empty request and keeps the topic optional", () => {
    expect(quickStartInput("   ", null, null)).toBeNull();
    expect(quickStartInput("найти", undefined, undefined)).toEqual({
      taskText: "найти",
      dataDir: undefined,
      agentMode: "explore",
      topicId: undefined,
    });
  });

  it("asks for a topic title before creating a topic", () => {
    expect(validateTopicInput("  ")).toBe("Название темы обязательно.");
    expect(validateTopicInput("Соль")).toBeNull();
    expect(validateTopicInput("т".repeat(201))).toBe("Название темы — не длиннее 200 символов.");
  });
});
