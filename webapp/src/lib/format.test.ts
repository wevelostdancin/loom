import { describe, expect, it } from "vitest";

import {
  INTERACTION_LABEL,
  STATUS_LABEL,
  STATUS_TONE,
  formatBytes,
  formatDuration,
  formatTokens,
  formatVerdict,
  plural,
  shortId,
  taskTitle,
  truncate,
} from "./format";

describe("format helpers", () => {
  it("labels every lifecycle status", () => {
    expect(STATUS_LABEL.waiting_hitl).toBe("ждёт подтверждения");
    expect(STATUS_LABEL.paused).toBe("на паузе");
    expect(STATUS_LABEL.refused).toBe("отказ");
    expect(Object.keys(STATUS_LABEL)).toHaveLength(8);
    expect(STATUS_TONE.refused).toBe("idle");
  });

  it("labels every HITL interaction kind", () => {
    expect(INTERACTION_LABEL.approval).toBe("подтверждение");
    expect(INTERACTION_LABEL.choice).toBe("выбор");
    expect(INTERACTION_LABEL.correction).toBe("исправление");
  });

  it("translates machine verdicts and preserves unknown values", () => {
    expect(formatVerdict("supported")).toBe("подтверждено");
    expect(formatVerdict("refuted")).toBe("опровергнуто");
    expect(formatVerdict("inconclusive")).toBe("недостаточно данных");
    expect(formatVerdict("custom")).toBe("custom");
  });

  it("formats durations", () => {
    expect(formatDuration(0)).toBe("—");
    expect(formatDuration(42)).toBe("42 с");
    expect(formatDuration(125)).toBe("2:05");
    expect(formatDuration(3700)).toBe("1 ч 1 мин");
  });

  it("formats token counts", () => {
    expect(formatTokens(0)).toBe("0");
    expect(formatTokens(950)).toBe("950");
    expect(formatTokens(1500)).toBe("1.5k");
    expect(formatTokens(25_000)).toBe("25k");
    expect(formatTokens(2_500_000)).toBe("2.5M");
  });

  it("formats bytes", () => {
    expect(formatBytes(null)).toBe("—");
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2.0 KB");
    expect(formatBytes(5 * 1024 * 1024)).toBe("5.0 MB");
  });

  it("truncates with an ellipsis and collapses whitespace", () => {
    expect(truncate("  a   b  ")).toBe("a b");
    expect(truncate("x".repeat(10), 5)).toBe("xxxx…");
  });

  it("falls back to the session id when there is no task text", () => {
    expect(taskTitle("  ", "abcdef0123456789")).toBe("Сессия abcdef01");
    expect(taskTitle("Analyse rice", "x")).toBe("Analyse rice");
  });

  it("shortens long ids", () => {
    expect(shortId("short")).toBe("short");
    expect(shortId("abcdefghijklmnop")).toBe("abcdefgh…mnop");
  });

  it("picks the Russian plural form", () => {
    expect(plural(1, "сессия", "сессии", "сессий")).toBe("сессия");
    expect(plural(2, "сессия", "сессии", "сессий")).toBe("сессии");
    expect(plural(5, "сессия", "сессии", "сессий")).toBe("сессий");
    expect(plural(11, "сессия", "сессии", "сессий")).toBe("сессий");
    expect(plural(21, "сессия", "сессии", "сессий")).toBe("сессия");
    expect(plural(112, "сессия", "сессии", "сессий")).toBe("сессий");
  });
});
