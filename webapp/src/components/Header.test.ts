import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { RunMode } from "../api/types";

import { Header } from "./Header";

function render(mode: RunMode): string {
  return renderToStaticMarkup(
    createElement(Header, {
      title: "Сборка корпуса",
      status: "done",
      sessionId: "demo-0006",
      mode,
      analysis: true,
      updatedAt: "2026-11-10T09:00:00Z",
      connected: true,
      tab: "transcript",
      onTab: () => {},
      onToggleSidebar: () => {},
      sidebarOpen: false,
      onPalette: () => {},
      onRefresh: () => {},
      busy: false,
    }),
  );
}

/** The visible copy, with tags and their attributes stripped. */
const copyOf = (html: string): string => html.replace(/<[^>]*>/g, " ");

describe("Header trust chip", () => {
  it("names the trust contract of an explore run, never the ecosystem (spec §3.3)", () => {
    const html = render("explore");
    expect(copyOf(html)).toContain("Без вердикта");
    expect(copyOf(html)).not.toMatch(/explore/i);
  });

  it("names the trust contract of a reproduce run, never the pipeline mode", () => {
    const html = render("reproduce");
    expect(copyOf(html)).toContain("Авторитетно");
    expect(copyOf(html)).not.toMatch(/reproduce|explore/i);
  });

  it("offers no research panes after the Explore ecosystem was removed", () => {
    const copy = copyOf(render("explore"));
    expect(copy).not.toContain("Корпус");
    expect(copy).not.toContain("Гипотезы");
  });
});
