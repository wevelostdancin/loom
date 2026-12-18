import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { MobileNav } from "./MobileNav";

function render(view: Parameters<typeof MobileNav>[0]["view"] = "sessions"): string {
  return renderToStaticMarkup(
    createElement(MobileNav, { view, onView: () => {}, onMore: () => {} }),
  );
}

/** Markup of the button that carries `label` (the list renders one per item). */
function buttonFor(html: string, label: string): string {
  const end = html.indexOf(`<span>${label}</span>`);
  expect(end, `button for ${label}`).toBeGreaterThanOrEqual(0);
  return html.slice(html.lastIndexOf("<button", end), end);
}

describe("MobileNav", () => {
  it("offers every destination, Экспорт included, plus the overflow button", () => {
    const html = render();

    // The grid has one column per button, so a missing destination is a page
    // reachable only through the inbox.
    expect(html.match(/mobile-nav-btn/g)).toHaveLength(7);
    for (const label of ["Анализы", "Ждут", "Партии", "Экспорт", "Пайплайны", "Скиллы", "Ещё"]) {
      expect(buttonFor(html, label)).toContain("mobile-nav-btn");
    }
  });

  it("marks the current destination, export included", () => {
    const html = render("export");

    expect(html.match(/aria-current="page"/g)).toHaveLength(1);
    expect(buttonFor(html, "Экспорт")).toContain('aria-current="page"');
    expect(buttonFor(html, "Партии")).not.toContain('aria-current="page"');
  });
});
