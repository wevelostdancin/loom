import { describe, expect, it } from "vitest";

import { firstLine, latestCompletedParagraphFirstLine, reasoningPreview } from "./reasoningPreview";

describe("firstLine", () => {
  it("returns the whole text when there is no newline", () => {
    expect(firstLine("одна строка")).toBe("одна строка");
  });

  it("stops at the first newline", () => {
    expect(firstLine("первая\nвторая")).toBe("первая");
  });
});

describe("latestCompletedParagraphFirstLine", () => {
  it("keeps the previous paragraph until the new first line completes", () => {
    expect(latestCompletedParagraphFirstLine("А\n\nБ")).toBe("А");
    expect(latestCompletedParagraphFirstLine("А\n\nБ\n")).toBe("Б");
    expect(latestCompletedParagraphFirstLine("А\n\nБ\nхвост")).toBe("Б");
  });

  it("advances at a paragraph boundary, not per token", () => {
    const head = "Первый абзац.\n\nВторой";
    expect(latestCompletedParagraphFirstLine(head)).toBe("Первый абзац.");
    expect(latestCompletedParagraphFirstLine(head + " абзац")).toBe("Первый абзац.");
    expect(latestCompletedParagraphFirstLine(head + " абзац\n")).toBe("Второй абзац");
  });

  it("takes the first line of a multi-line paragraph", () => {
    const text = "первая строка\nвторая строка\n\nследующий абзац\nхвост";
    expect(latestCompletedParagraphFirstLine(text)).toBe("следующий абзац");
  });

  it("ignores blank lines that carry indentation", () => {
    expect(latestCompletedParagraphFirstLine("А\n \t\nБ\n\n")).toBe("Б");
  });

  it("handles CRLF paragraphs", () => {
    expect(latestCompletedParagraphFirstLine("А\r\n\r\nБ\r\nхвост")).toBe("Б");
    expect(latestCompletedParagraphFirstLine("А\r\n\r\nБ")).toBe("А");
  });

  it("returns an empty preview before the first line completes", () => {
    expect(latestCompletedParagraphFirstLine("только начало")).toBe("");
  });

  it("returns an empty preview for empty text", () => {
    expect(latestCompletedParagraphFirstLine("")).toBe("");
  });
});

describe("reasoningPreview", () => {
  it("advances only when a new paragraph's first line ends", () => {
    const streaming = "Первый абзац.\n\nВторой";
    expect(reasoningPreview(streaming, true)).toBe("Первый абзац.");
    expect(reasoningPreview(streaming + " абзац", true)).toBe("Первый абзац.");
    expect(reasoningPreview(streaming + " абзац\n", true)).toBe("Второй абзац");
  });

  it("keeps the first line once the run settles", () => {
    expect(reasoningPreview("Итог: данные готовы.\n\nДальше — запуск.", false)).toBe(
      "Итог: данные готовы.",
    );
  });

  it("drops Markdown emphasis markers from the preview", () => {
    expect(reasoningPreview("**Проверю** образец", false)).toBe("Проверю образец");
  });

  it("returns an empty string for empty reasoning", () => {
    expect(reasoningPreview("", true)).toBe("");
    expect(reasoningPreview("", false)).toBe("");
  });
});
