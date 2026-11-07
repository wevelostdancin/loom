import { describe, expect, it } from "vitest";

import { detectSuggestion } from "./Composer";

describe("composer suggestions", () => {
  it("detects an @path token at the caret", () => {
    const text = "проанализируй @rice";
    const suggestion = detectSuggestion(text, text.length);
    expect(suggestion).toEqual({ kind: "path", start: 14, query: "rice" });
  });

  it("detects a /skill token at the start of the input", () => {
    const text = "/fastq";
    expect(detectSuggestion(text, text.length)).toEqual({
      kind: "skill",
      start: 0,
      query: "fastq",
    });
  });

  it("ignores an e-mail address and a closed token", () => {
    expect(detectSuggestion("mail me at a@b", 15)).toBeNull();
    expect(detectSuggestion("@rice ", 7)).toBeNull();
  });
});
