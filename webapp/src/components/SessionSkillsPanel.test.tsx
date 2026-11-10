import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../api/client";
import type { SessionSkillView } from "../api/types";
import {
  applySessionSkillReset,
  applySessionSkillToggle,
  replaceSessionSkill,
  SessionSkillsBody,
  SessionSkillsPanel,
  sessionDefaultEnabled,
  sessionToggleEnabled,
} from "./SessionSkillsPanel";

vi.mock("../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/client")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      sessionSkills: vi.fn(),
      setSessionSkill: vi.fn(),
    },
  };
});

function row(overrides: Partial<SessionSkillView> = {}): SessionSkillView {
  return {
    name: "fastq-qc",
    description: "Контроль качества коротких ридов",
    when: "FASTQ перед сборкой",
    category: "qc",
    pipelines: ["fastq-qc-local"],
    version: "2",
    source: "bundled",
    path: "/skills/fastq-qc/SKILL.md",
    enabled: true,
    pinned: false,
    required: false,
    unknown_pipelines: [],
    effective_enabled: true,
    session_override: null,
    ...overrides,
  };
}

function body(props: Partial<Parameters<typeof SessionSkillsBody>[0]> = {}): string {
  return renderToStaticMarkup(
    createElement(SessionSkillsBody, {
      status: "ready",
      skills: [row()],
      error: null,
      busy: null,
      onToggle: () => {},
      onReset: () => {},
      onRetry: () => {},
      ...props,
    }),
  );
}

beforeEach(() => {
  vi.mocked(api.sessionSkills).mockReset();
  vi.mocked(api.setSessionSkill).mockReset();
});

describe("SessionSkillsPanel", () => {
  it("renders nothing when no session is open", () => {
    expect(renderToStaticMarkup(createElement(SessionSkillsPanel, { sessionId: "" }))).toBe("");
    expect(api.sessionSkills).not.toHaveBeenCalled();
  });

  it("renders the panel shell for an open session", () => {
    const html = renderToStaticMarkup(createElement(SessionSkillsPanel, { sessionId: "s1" }));
    expect(html).toContain("Настройки этой сессии");
  });
});

describe("SessionSkillsBody", () => {
  it("shows a skeleton while the list loads", () => {
    const html = body({ status: "loading", skills: [] });
    expect(html).toContain("skeleton");
    expect(html).not.toContain("Скиллов пока нет");
  });

  it("shows the error and a retry instead of rows", () => {
    const html = body({ status: "error", skills: [], error: "500 Internal Server Error" });
    expect(html).toContain("Не удалось загрузить скиллы сессии");
    expect(html).toContain("500 Internal Server Error");
    expect(html).toContain("Повторить");
    expect(html).not.toContain("ssp-list");
  });

  it("says when the session has no skills", () => {
    expect(body({ skills: [] })).toContain("Скиллов пока нет");
  });

  it("marks pinned and required rows", () => {
    const pinned = body({ skills: [row({ pinned: true })] });
    expect(pinned).toContain("закреплён");

    const required = body({ skills: [row({ required: true, pinned: true })] });
    expect(required).toContain("обязательный");
  });

  it("disables the switch of a required skill and explains why", () => {
    const html = body({ skills: [row({ required: true, pinned: true })] });
    expect(html).toMatch(/role="switch"[^>]*disabled/);
    expect(html).toContain("Обязательный скилл: его нельзя выключить в сессии");
    expect(html).toContain("обязательный, в сессии выключить нельзя");
  });

  it("shows the global state when the session differs from it", () => {
    const offHere = body({ skills: [row({ effective_enabled: false, session_override: "off" })] });
    expect(offHere).toContain("глобально включён");

    const onHere = body({
      skills: [row({ enabled: false, effective_enabled: true, session_override: "on" })],
    });
    expect(onHere).toContain("глобально выключен");
  });

  it("hints the inherited value and offers a reset for an override", () => {
    expect(body({ skills: [row({ session_override: null })] })).toContain("по умолчанию");
    const overridden = body({
      skills: [row({ session_override: "off", effective_enabled: false })],
    });
    expect(overridden).toContain('aria-label="Сбросить скилл fastq-qc к значению по умолчанию"');
  });
});

describe("session helpers", () => {
  it("treats pinned and required rows as on by default", () => {
    expect(sessionDefaultEnabled(row({ pinned: true, enabled: false }))).toBe(true);
    expect(sessionDefaultEnabled(row({ required: true, enabled: false }))).toBe(true);
    expect(sessionDefaultEnabled(row({ enabled: true }))).toBe(true);
    expect(sessionDefaultEnabled(row({ enabled: false }))).toBe(false);
  });

  it("asks for the opposite of the effective value", () => {
    expect(sessionToggleEnabled(row({ effective_enabled: true }))).toBe(false);
    expect(sessionToggleEnabled(row({ effective_enabled: false }))).toBe(true);
  });

  it("folds one updated row back into the list", () => {
    const skills = [row(), row({ name: "sarek" })];
    const updated = row({ effective_enabled: false, session_override: "off" });
    const merged = replaceSessionSkill(skills, updated);
    expect(merged[0]).toEqual(updated);
    expect(merged[1]).toBe(skills[1]);
  });
});

describe("applySessionSkillToggle", () => {
  it("sends the session toggle through the client", async () => {
    const updated = row({ effective_enabled: false, session_override: "off" });
    vi.mocked(api.setSessionSkill).mockResolvedValue(updated);

    const result = await applySessionSkillToggle("s1", row({ effective_enabled: true }));

    expect(api.setSessionSkill).toHaveBeenCalledWith("s1", "fastq-qc", false);
    expect(result).toBe(updated);
  });

  it("never turns off a required skill and does not call the API", async () => {
    const result = await applySessionSkillToggle("s1", row({ required: true, pinned: true }));
    expect(result).toBeNull();
    expect(api.setSessionSkill).not.toHaveBeenCalled();
  });
});

describe("applySessionSkillReset", () => {
  it("asks for the default value of the row", async () => {
    const updated = row({ session_override: null });
    vi.mocked(api.setSessionSkill).mockResolvedValue(updated);

    await applySessionSkillReset("s1", row({ effective_enabled: false, session_override: "off" }));

    expect(api.setSessionSkill).toHaveBeenCalledWith("s1", "fastq-qc", true);
  });
});
