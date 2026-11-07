import { describe, expect, it } from "vitest";

import { splitStreaming } from "./streaming";

describe("splitStreaming", () => {
  it("keeps a paragraph with no settled block as the tail", () => {
    expect(splitStreaming("just one line")).toEqual({ settled: "", tail: "just one line" });
  });

  it("settles completed paragraphs and keeps the unfinished tail", () => {
    expect(splitStreaming("first\n\nsecond")).toEqual({
      settled: "first\n\n",
      tail: "second",
    });
  });

  it("settles a whole fenced block once a blank line closes it", () => {
    const text = "intro\n\n```\ncode\n\nmore\n```\n\ntail";
    expect(splitStreaming(text)).toEqual({
      settled: "intro\n\n```\ncode\n\nmore\n```\n\n",
      tail: "tail",
    });
  });

  it("never cuts inside a fence that is still open", () => {
    const text = "```\ncode\n\nstill code";
    expect(splitStreaming(text)).toEqual({ settled: "", tail: text });
  });

  it("does not settle the block before an open fence", () => {
    const text = "intro\n\n```\ncode\n\nmore\n```\ntail";
    expect(splitStreaming(text)).toEqual({
      settled: "intro\n\n",
      tail: "```\ncode\n\nmore\n```\ntail",
    });
  });
});
